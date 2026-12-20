"""Soniox real-time streaming speech-to-text engine for Vocalinux.

Connects to the Soniox real-time WebSocket API
(``wss://stt-rt.soniox.com/transcribe-websocket``) using a minimal pure-stdlib
RFC 6455 client so no extra Python dependency or lockfile churn is required.

Authentication uses the ``Authorization: Bearer <api_key>`` HTTP upgrade header
(the legacy ``api_key`` JSON field is deprecated). API keys can be configured
in Settings or supplied via the ``SONIOX_API_KEY`` environment variable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import socket
import ssl
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from ...utils.vosk_model_info import SUPPORTED_LANGUAGES

logger = logging.getLogger(__name__)

DEFAULT_SONIOX_ENDPOINT = "wss://stt-rt.soniox.com/transcribe-websocket"
DEFAULT_SONIOX_MODEL = "stt-rt-v6"
SONIOX_MODEL_PRESETS: tuple[str, ...] = (
    "stt-rt-v6",
    "stt-rt-v5",
    "stt-rt-preview",
)
SONIOX_SAMPLE_RATE = 16000
SONIOX_CHANNELS = 1
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_CONTROL_TOKENS = frozenset({"<end>", "<fin>"})

_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


class WebSocketError(RuntimeError):
    """Raised when a WebSocket handshake or frame operation fails."""


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    """Read exactly ``count`` bytes from ``sock``, raising EOFError on close."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        data = sock.recv(remaining)
        if not data:
            raise EOFError("WebSocket connection closed unexpectedly")
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks)


def _xor_mask(payload: bytes, mask_key: bytes) -> bytes:
    """Apply a 4-byte RFC 6455 XOR mask using C-speed big-int arithmetic."""
    length = len(payload)
    if length == 0:
        return b""
    repeated = (mask_key * ((length + 3) // 4))[:length]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(
        length, "big"
    )


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Encode a single masked RFC 6455 client-to-server WebSocket frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))

    mask_key = os.urandom(4)
    header.extend(mask_key)
    if length == 0:
        return bytes(header)
    return bytes(header) + _xor_mask(payload, mask_key)


class _SimpleWebSocket:
    """Minimal thread-safe RFC 6455 WebSocket client backed by stdlib sockets."""

    def __init__(
        self,
        url: str,
        headers: Optional[dict[str, str]] = None,
        connect_timeout: float = 10.0,
        read_timeout: float = 0.5,
    ) -> None:
        self.url = url
        self._headers = dict(headers or {})
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._closed = False
        self._leftover = bytearray()

    @property
    def is_closed(self) -> bool:
        """Return True after close() has been called or the socket dropped."""
        return self._closed

    def _read_exact(self, count: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        if self._leftover:
            take = min(count, len(self._leftover))
            out.extend(self._leftover[:take])
            del self._leftover[:take]
        remaining = count - len(out)
        if remaining > 0:
            out.extend(_recv_exact(self._sock, remaining))
        return bytes(out)

    def connect(self) -> None:
        """Open the TCP/TLS connection and complete the HTTP/1.1 upgrade."""
        parsed = urlparse(self.url)
        if parsed.scheme not in ("ws", "wss"):
            raise WebSocketError(f"Unsupported WebSocket scheme in URL: {self.url}")
        host = parsed.hostname
        if not host:
            raise WebSocketError(f"Missing hostname in WebSocket URL: {self.url}")
        use_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=self._connect_timeout)
        if use_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock

        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host_header = (
                host
                if (use_tls and port == 443) or (not use_tls and port == 80)
                else f"{host}:{port}"
            )
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host_header}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
            ]
            for name, value in self._headers.items():
                # Reject CR/LF header injection from user-supplied keys.
                clean_name = str(name).replace("\r", "").replace("\n", "")
                clean_val = str(value).replace("\r", "").replace("\n", "")
                lines.append(f"{clean_name}: {clean_val}")
            request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
            sock.sendall(request)

            response = bytearray()
            while b"\r\n\r\n" not in response:
                chunk = sock.recv(4096)
                if not chunk:
                    raise WebSocketError("Server closed connection during WebSocket handshake")
                response.extend(chunk)
                if len(response) > 65536:
                    raise WebSocketError("WebSocket handshake response headers too large")

            sep = response.index(b"\r\n\r\n")
            header_bytes = bytes(response[:sep])
            self._leftover = bytearray(response[sep + 4 :])
            header_text = header_bytes.decode("latin-1")
            header_lines = header_text.split("\r\n")
            status_line = header_lines[0] if header_lines else ""
            if " 101 " not in status_line and not status_line.endswith(" 101"):
                body_preview = bytes(self._leftover[:512]).decode("utf-8", errors="replace").strip()
                detail = f" — {body_preview}" if body_preview else ""
                raise WebSocketError(f"WebSocket upgrade rejected ({status_line}){detail}")

            resp_headers: dict[str, str] = {}
            for line in header_lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_headers[k.strip().lower()] = v.strip()

            expected_accept = base64.b64encode(
                hashlib.sha1((key + _WS_MAGIC_GUID).encode("ascii")).digest()
            ).decode("ascii")
            actual_accept = resp_headers.get("sec-websocket-accept", "")
            if actual_accept != expected_accept:
                raise WebSocketError("Invalid Sec-WebSocket-Accept header from server")

            sock.settimeout(self._read_timeout)
            self._sock = sock
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def send_text(self, text: str) -> None:
        """Send a UTF-8 text WebSocket frame."""
        self._send_frame(_OP_TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        """Send a binary WebSocket frame."""
        self._send_frame(_OP_BINARY, data)

    def send_ping(self, data: bytes = b"") -> None:
        """Send a WebSocket ping control frame."""
        self._send_frame(_OP_PING, data[:125])

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            if self._closed or self._sock is None:
                raise WebSocketError("WebSocket is closed")
            frame = _encode_ws_frame(opcode, payload)
            try:
                self._sock.sendall(frame)
            except OSError as exc:
                self._closed = True
                raise WebSocketError(f"Failed sending WebSocket frame: {exc}") from exc

    def recv_message(self) -> Optional[str | bytes]:
        """Receive one complete text or binary message.

        Returns ``None`` on clean close or EOF. Raises ``socket.timeout`` when
        no frame arrives within ``read_timeout``.
        """
        if self._closed or self._sock is None:
            return None

        frag_opcode: Optional[int] = None
        frag_buffer = bytearray()

        while not self._closed:
            first_two = self._read_exact(2)
            b0, b1 = first_two[0], first_two[1]
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]

            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length > 0 else b""
            if masked:
                payload = _xor_mask(payload, mask_key)

            if opcode == _OP_PING:
                try:
                    self._send_frame(_OP_PONG, payload[:125])
                except WebSocketError:
                    return None
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                self.close()
                return None

            if opcode == _OP_CONT:
                if frag_opcode is None:
                    continue
                frag_buffer.extend(payload)
                if fin:
                    msg_bytes = bytes(frag_buffer)
                    msg_op = frag_opcode
                    frag_opcode = None
                    frag_buffer.clear()
                    return (
                        msg_bytes.decode("utf-8", errors="replace")
                        if msg_op == _OP_TEXT
                        else msg_bytes
                    )
                continue

            if not fin:
                frag_opcode = opcode
                frag_buffer = bytearray(payload)
                continue

            if opcode == _OP_TEXT:
                return payload.decode("utf-8", errors="replace")
            if opcode == _OP_BINARY:
                return payload

        return None

    def close(self) -> None:
        """Send a best-effort close frame and close the underlying socket."""
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            sock = self._sock
            self._sock = None
        if sock is None:
            return
        try:
            sock.sendall(_encode_ws_frame(_OP_CLOSE, struct.pack("!H", 1000)))
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def resolve_soniox_api_key(configured_key: str = "") -> str:
    """Return configured Soniox API key, falling back to ``SONIOX_API_KEY``."""
    key = (configured_key or "").strip()
    if key:
        return key
    return os.environ.get("SONIOX_API_KEY", "").strip()


def language_to_soniox_hints(language_id: str, custom_hints: str = "") -> list[str]:
    """Build Soniox ``language_hints`` list from explicit hints or Vocalinux language."""
    if custom_hints and custom_hints.strip():
        return [part.strip().lower() for part in custom_hints.split(",") if part.strip()]
    if not language_id or language_id == "auto":
        return []
    info = SUPPORTED_LANGUAGES.get(language_id, {})
    code = info.get("whisper") if isinstance(info, dict) else None
    if isinstance(code, str) and code:
        return [code]
    base = language_id.split("-", 1)[0].strip().lower()
    return [base] if base and base != "auto" else []


def build_soniox_context(raw_context: str) -> Optional[dict[str, Any]]:
    """Parse user context text into Soniox's ``context`` configuration object.

    Comma-separated values become ``{"terms": [...]}``; multi-line or prose
    descriptions become ``{"text": ...}``.
    """
    text = (raw_context or "").strip()
    if not text:
        return None
    if "\n" not in text and "," in text:
        terms = [t.strip() for t in text.split(",") if t.strip()]
        if terms:
            return {"terms": terms}
    return {"text": text}


@dataclass
class SonioxToken:
    """Single token returned by Soniox real-time streaming API."""

    text: str
    is_final: bool
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    confidence: Optional[float] = None
    speaker: Optional[str] = None
    language: Optional[str] = None


@dataclass
class SonioxTranscriptEvent:
    """Parsed transcription update emitted by :class:`SonioxRealtimeSession`."""

    final_text: str = ""
    non_final_text: str = ""
    speaker: Optional[str] = None
    language: Optional[str] = None
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    utterance_ended: bool = False
    finalized: bool = False
    finished: bool = False
    raw_tokens: list[SonioxToken] = field(default_factory=list)


@dataclass
class SonioxConfig:
    """Configuration for a Soniox real-time WebSocket session."""

    api_key: str = ""
    model: str = DEFAULT_SONIOX_MODEL
    endpoint_url: str = DEFAULT_SONIOX_ENDPOINT
    sample_rate: int = SONIOX_SAMPLE_RATE
    num_channels: int = SONIOX_CHANNELS
    language_hints: list[str] = field(default_factory=list)
    enable_language_identification: bool = True
    enable_speaker_diarization: bool = False
    enable_endpoint_detection: bool = True
    context: Optional[str] = None
    keepalive_interval_s: float = 10.0

    def to_start_payload(self) -> dict[str, Any]:
        """Serialize the initial JSON configuration frame (without deprecated api_key)."""
        payload: dict[str, Any] = {
            "model": (self.model or DEFAULT_SONIOX_MODEL).strip(),
            "audio_format": "pcm_s16le",
            "sample_rate": int(self.sample_rate),
            "num_channels": int(self.num_channels),
            "enable_language_identification": bool(self.enable_language_identification),
            "enable_speaker_diarization": bool(self.enable_speaker_diarization),
            "enable_endpoint_detection": bool(self.enable_endpoint_detection),
        }
        if self.language_hints:
            payload["language_hints"] = list(self.language_hints)
        parsed_ctx = build_soniox_context(self.context or "")
        if parsed_ctx:
            payload["context"] = parsed_ctx
        return payload


def parse_soniox_message(payload: dict[str, Any]) -> SonioxTranscriptEvent:
    """Convert one Soniox JSON response message into a :class:`SonioxTranscriptEvent`."""
    tokens_raw = payload.get("tokens") or []
    final_parts: list[str] = []
    non_final_parts: list[str] = []
    parsed_tokens: list[SonioxToken] = []
    utterance_ended = False
    finalized = False
    speaker: Optional[str] = None
    language: Optional[str] = None
    min_start: Optional[int] = None
    max_end: Optional[int] = None

    for item in tokens_raw:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", ""))
        is_final = bool(item.get("is_final", False))
        if text == "<end>":
            utterance_ended = True
            continue
        if text == "<fin>":
            finalized = True
            continue
        if text in _CONTROL_TOKENS:
            continue

        tok_speaker_raw = item.get("speaker")
        tok_speaker = str(tok_speaker_raw) if tok_speaker_raw is not None else None
        tok_lang = item.get("language")
        tok_start = item.get("start_ms")
        tok_end = item.get("end_ms")
        if tok_end is None and tok_start is not None and item.get("duration_ms") is not None:
            try:
                tok_end = int(tok_start) + int(item["duration_ms"])
            except (TypeError, ValueError):
                tok_end = None

        start_int = int(tok_start) if isinstance(tok_start, (int, float)) else None
        end_int = int(tok_end) if isinstance(tok_end, (int, float)) else None
        conf = item.get("confidence")
        conf_float = float(conf) if isinstance(conf, (int, float)) else None

        parsed_tokens.append(
            SonioxToken(
                text=text,
                is_final=is_final,
                start_ms=start_int,
                end_ms=end_int,
                confidence=conf_float,
                speaker=tok_speaker,
                language=str(tok_lang) if tok_lang else None,
            )
        )
        if tok_speaker is not None and speaker is None:
            speaker = tok_speaker
        if tok_lang and language is None:
            language = str(tok_lang)
        if start_int is not None and (min_start is None or start_int < min_start):
            min_start = start_int
        if end_int is not None and (max_end is None or end_int > max_end):
            max_end = end_int

        if is_final:
            final_parts.append(text)
        else:
            non_final_parts.append(text)

    return SonioxTranscriptEvent(
        final_text="".join(final_parts),
        non_final_text="".join(non_final_parts),
        speaker=speaker,
        language=language,
        start_ms=min_start,
        end_ms=max_end,
        utterance_ended=utterance_ended,
        finalized=finalized,
        finished=bool(payload.get("finished", False)),
        raw_tokens=parsed_tokens,
    )


def format_soniox_error(payload: dict[str, Any]) -> str:
    """Format a Soniox JSON error response for logging and user display."""
    code = payload.get("error_code")
    err_type = payload.get("error_type") or "error"
    message = payload.get("error_message") or "Unknown Soniox error"
    request_id = payload.get("request_id")
    parts = [f"Soniox {err_type}"]
    if code is not None:
        parts[0] = f"Soniox {code} ({err_type})"
    parts.append(str(message))
    if request_id:
        parts.append(f"[request_id={request_id}]")
    return ": ".join(parts[:2]) + (f" {parts[2]}" if len(parts) > 2 else "")


class SonioxRealtimeSession:
    """Manages one bidirectional streaming Soniox WebSocket session."""

    def __init__(
        self,
        config: SonioxConfig,
        on_event: Optional[Callable[[SonioxTranscriptEvent], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self._on_event = on_event
        self._on_error = on_error
        self._ws: Optional[_SimpleWebSocket] = None
        self._send_queue: queue.Queue[object] = queue.Queue()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._finished_event = threading.Event()
        self._finalized_event = threading.Event()
        self._final_lock = threading.Lock()
        self._accumulated_final: list[str] = []
        self._last_error: Optional[str] = None
        self._sender_thread: Optional[threading.Thread] = None
        self._receiver_thread: Optional[threading.Thread] = None
        self._started = False

    @property
    def last_error(self) -> Optional[str]:
        """Return the most recent session error message, if any."""
        return self._last_error

    @property
    def is_active(self) -> bool:
        """Return True while the session has been started and not stopped."""
        return self._started and not self._stop_event.is_set()

    def get_accumulated_text(self) -> str:
        """Return all finalized text received in this session so far."""
        with self._final_lock:
            return "".join(self._accumulated_final).strip()

    def start(self, wait_connected: bool = False, timeout: float = 10.0) -> bool:
        """Start background streaming threads and connect to Soniox.

        When ``wait_connected`` is False (default for push-to-talk), audio
        chunks queued via :meth:`send_audio` are buffered while the TLS
        handshake finishes so initial syllables are never lost.
        """
        api_key = resolve_soniox_api_key(self.config.api_key)
        if not api_key:
            self._record_error(
                "Missing Soniox API key. Configure it in Settings → Speech Model or set SONIOX_API_KEY."
            )
            return False

        self._started = True
        self._sender_thread = threading.Thread(
            target=self._run_session,
            args=(api_key,),
            name="soniox-sender",
            daemon=True,
        )
        self._sender_thread.start()

        if wait_connected:
            self._ready_event.wait(timeout=timeout)
            return self._last_error is None and self._ws is not None and not self._ws.is_closed
        return True

    def send_audio(self, pcm_bytes: bytes) -> None:
        """Queue a raw ``pcm_s16le`` chunk for streaming to Soniox."""
        if not pcm_bytes or self._stop_event.is_set():
            return
        self._send_queue.put(pcm_bytes)

    def send_keepalive(self) -> None:
        """Queue a ``{"type": "keepalive"}`` control frame to prevent idle timeouts."""
        if self._stop_event.is_set():
            return
        self._send_queue.put({"type": "keepalive"})

    def finalize(self, wait_timeout: float = 0.0) -> bool:
        """Request manual finalization of pending non-final tokens."""
        if self._stop_event.is_set():
            return False
        self._finalized_event.clear()
        self._send_queue.put({"type": "finalize"})
        if wait_timeout > 0:
            return self._finalized_event.wait(timeout=wait_timeout)
        return True

    def finish(self, wait_timeout: float = 5.0) -> str:
        """Finalize pending audio, signal end-of-stream, and return full final text."""
        if not self._started:
            return ""
        # Ensure handshake had a chance to finish if stop arrives immediately after start.
        if not self._ready_event.is_set() and not self._stop_event.is_set():
            self._ready_event.wait(timeout=min(wait_timeout, 5.0))

        if not self._stop_event.is_set():
            self._send_queue.put({"type": "finalize"})
            self._send_queue.put(b"")  # Empty binary frame signals end of audio stream.
            self._finished_event.wait(timeout=wait_timeout)

        self.close()
        return self.get_accumulated_text()

    def close(self) -> None:
        """Stop threads and close the WebSocket connection cleanly."""
        self._stop_event.set()
        self._ready_event.set()
        self._finished_event.set()
        self._finalized_event.set()
        self._send_queue.put(None)
        ws = self._ws
        if ws is not None:
            ws.close()
        current = threading.current_thread()
        if self._sender_thread and self._sender_thread is not current:
            self._sender_thread.join(timeout=1.0)
        if self._receiver_thread and self._receiver_thread is not current:
            self._receiver_thread.join(timeout=1.0)
        self._started = False

    def _record_error(self, message: str) -> None:
        self._last_error = message
        logger.error("%s", message)
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:
                logger.debug("Soniox on_error callback raised", exc_info=True)

    def _run_session(self, api_key: str) -> None:
        ws = _SimpleWebSocket(
            self.config.endpoint_url,
            headers={"Authorization": f"Bearer {api_key}"},
            connect_timeout=10.0,
            read_timeout=0.4,
        )
        try:
            ws.connect()
            ws.send_text(json.dumps(self.config.to_start_payload()))
            self._ws = ws
            self._ready_event.set()
        except Exception as exc:
            self._ready_event.set()
            self._finished_event.set()
            self._record_error(f"Failed to connect to Soniox: {exc}")
            return

        self._receiver_thread = threading.Thread(
            target=self._receive_loop,
            args=(ws,),
            name="soniox-receiver",
            daemon=True,
        )
        self._receiver_thread.start()

        last_sent = time.monotonic()
        keepalive_interval = max(2.0, min(15.0, float(self.config.keepalive_interval_s)))
        try:
            while not self._stop_event.is_set() and not ws.is_closed:
                wait_s = max(0.1, min(1.0, keepalive_interval - (time.monotonic() - last_sent)))
                try:
                    item = self._send_queue.get(timeout=wait_s)
                except queue.Empty:
                    if time.monotonic() - last_sent >= keepalive_interval:
                        ws.send_text(json.dumps({"type": "keepalive"}))
                        last_sent = time.monotonic()
                    continue

                if item is None:
                    break
                if isinstance(item, bytes):
                    ws.send_binary(item)
                    last_sent = time.monotonic()
                    if len(item) == 0:
                        # End-of-stream sent; wait for receiver to finish draining.
                        while not self._stop_event.is_set() and not self._finished_event.is_set():
                            self._finished_event.wait(timeout=0.2)
                        break
                elif isinstance(item, dict):
                    ws.send_text(json.dumps(item))
                    last_sent = time.monotonic()
        except WebSocketError as exc:
            if not self._stop_event.is_set():
                self._record_error(f"Soniox send error: {exc}")
        finally:
            ws.close()
            self._finished_event.set()

    def _receive_loop(self, ws: _SimpleWebSocket) -> None:
        try:
            while not self._stop_event.is_set() and not ws.is_closed:
                try:
                    message = ws.recv_message()
                except socket.timeout:
                    continue
                if message is None:
                    break
                if isinstance(message, bytes):
                    continue
                try:
                    payload = json.loads(message)
                except json.JSONDecodeError as exc:
                    logger.warning("Ignoring non-JSON Soniox message: %s", exc)
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("error_code") is not None or payload.get("error_message"):
                    self._record_error(format_soniox_error(payload))
                    break

                event = parse_soniox_message(payload)
                if event.final_text:
                    with self._final_lock:
                        self._accumulated_final.append(event.final_text)
                if event.finalized:
                    self._finalized_event.set()
                if self._on_event is not None:
                    try:
                        self._on_event(event)
                    except Exception:
                        logger.debug("Soniox on_event callback raised", exc_info=True)
                if event.finished:
                    self._finished_event.set()
                    break
        except (EOFError, OSError, WebSocketError) as exc:
            if not self._stop_event.is_set():
                self._record_error(f"Soniox receive error: {exc}")
        finally:
            self._finished_event.set()
            self._finalized_event.set()


class SonioxEngine:
    """Speech recognition engine adapter wrapping :class:`SonioxRealtimeSession`."""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_SONIOX_MODEL,
        endpoint_url: str = DEFAULT_SONIOX_ENDPOINT,
        language: str = "auto",
        language_hints: str = "",
        enable_speaker_diarization: bool = False,
        enable_language_identification: bool = True,
        context: str = "",
    ) -> None:
        self.api_key = api_key
        self.model = model or DEFAULT_SONIOX_MODEL
        self.endpoint_url = endpoint_url or DEFAULT_SONIOX_ENDPOINT
        self.language = language or "auto"
        self.language_hints = language_hints or ""
        self.enable_speaker_diarization = bool(enable_speaker_diarization)
        self.enable_language_identification = bool(enable_language_identification)
        self.context = context or ""
        self._ready = False

    @property
    def effective_api_key(self) -> str:
        """Resolve configured API key or ``SONIOX_API_KEY`` environment variable."""
        return resolve_soniox_api_key(self.api_key)

    def init(self) -> None:
        """Validate configuration so the engine is ready to open streaming sessions."""
        if not self.effective_api_key:
            self._ready = False
            raise ValueError(
                "Soniox API key is required. Enter it in Settings → Speech Model or set SONIOX_API_KEY."
            )
        self._ready = True
        logger.info(
            "Initialized Soniox real-time engine (model=%s, endpoint=%s)",
            self.model,
            self.endpoint_url,
        )

    def is_ready(self) -> bool:
        """Return True when an API key is available and init() succeeded."""
        return self._ready and bool(self.effective_api_key)

    def build_config(
        self,
        *,
        enable_endpoint_detection: bool = True,
        enable_speaker_diarization: Optional[bool] = None,
        language: Optional[str] = None,
    ) -> SonioxConfig:
        """Construct a :class:`SonioxConfig` for a new streaming session."""
        lang = language if language is not None else self.language
        diarize = (
            self.enable_speaker_diarization
            if enable_speaker_diarization is None
            else bool(enable_speaker_diarization)
        )
        return SonioxConfig(
            api_key=self.effective_api_key,
            model=self.model,
            endpoint_url=self.endpoint_url,
            sample_rate=SONIOX_SAMPLE_RATE,
            num_channels=SONIOX_CHANNELS,
            language_hints=language_to_soniox_hints(lang, self.language_hints),
            enable_language_identification=self.enable_language_identification,
            enable_speaker_diarization=diarize,
            enable_endpoint_detection=enable_endpoint_detection,
            context=self.context,
        )

    def create_session(
        self,
        on_event: Optional[Callable[[SonioxTranscriptEvent], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        *,
        enable_endpoint_detection: bool = True,
        enable_speaker_diarization: Optional[bool] = None,
        language: Optional[str] = None,
    ) -> SonioxRealtimeSession:
        """Create a new bidirectional streaming session."""
        cfg = self.build_config(
            enable_endpoint_detection=enable_endpoint_detection,
            enable_speaker_diarization=enable_speaker_diarization,
            language=language,
        )
        return SonioxRealtimeSession(cfg, on_event=on_event, on_error=on_error)

    def transcribe(self, audio_buffer: list[bytes]) -> str:
        """Transcribe a buffered list of 16kHz mono ``pcm_s16le`` chunks."""
        if not audio_buffer:
            return ""
        session = self.create_session(enable_endpoint_detection=False)
        if not session.start(wait_connected=True, timeout=10.0):
            raise RuntimeError(session.last_error or "Could not connect to Soniox")
        try:
            for chunk in audio_buffer:
                session.send_audio(chunk)
            return session.finish(wait_timeout=8.0)
        finally:
            session.close()

    def test_connection(self, timeout: float = 8.0) -> tuple[bool, str]:
        """Verify API key and WebSocket connectivity without sending audio."""
        api_key = self.effective_api_key
        if not api_key:
            return False, "API key is empty (and SONIOX_API_KEY is not set)."
        cfg = self.build_config(enable_endpoint_detection=False)
        session = SonioxRealtimeSession(cfg)
        ok = session.start(wait_connected=True, timeout=timeout)
        if not ok:
            err = session.last_error or "Connection failed."
            session.close()
            return False, err
        session.finish(wait_timeout=min(timeout, 4.0))
        if session.last_error:
            return False, session.last_error
        return True, f"Connected to Soniox ({self.model})."

    def cleanup(self) -> None:
        """Mark the engine uninitialized."""
        self._ready = False
