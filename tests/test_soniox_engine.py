"""Unit and loopback WebSocket tests for the Soniox real-time STT engine."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from typing import Any
from unittest.mock import patch

import pytest

from vocalinux.speech_recognition.engines.soniox_engine import (
    DEFAULT_SONIOX_MODEL,
    SonioxConfig,
    SonioxEngine,
    SonioxRealtimeSession,
    _encode_ws_frame,
    build_soniox_context,
    format_soniox_error,
    language_to_soniox_hints,
    parse_soniox_message,
    resolve_soniox_api_key,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_send(conn: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    conn.sendall(bytes(header) + payload)


def _ws_server_recv(conn: socket.socket) -> tuple[int, bytes]:
    b0, b1 = conn.recv(2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", conn.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", conn.recv(8))[0]
    mask = conn.recv(4) if masked else b""
    buf = bytearray()
    while len(buf) < length:
        chunk = conn.recv(length - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(buf)) if masked else bytes(buf)
    return opcode, payload


def test_resolve_api_key_prefers_configured_then_env(monkeypatch):
    monkeypatch.setenv("SONIOX_API_KEY", "env-secret")
    assert resolve_soniox_api_key("cfg-secret") == "cfg-secret"
    assert resolve_soniox_api_key("  ") == "env-secret"
    monkeypatch.delenv("SONIOX_API_KEY")
    assert resolve_soniox_api_key("") == ""


def test_language_hints_and_context_helpers():
    assert language_to_soniox_hints("auto", "") == []
    assert language_to_soniox_hints("en-us", "") == ["en"]
    assert language_to_soniox_hints("de", "") == ["de"]
    assert language_to_soniox_hints("de", "en, fr ") == ["en", "fr"]

    assert build_soniox_context("") is None
    assert build_soniox_context("Vocalinux, NixOS, Soniox") == {
        "terms": ["Vocalinux", "NixOS", "Soniox"]
    }
    assert build_soniox_context("Technical meeting about voice dictation.") == {
        "text": "Technical meeting about voice dictation."
    }


def test_start_payload_omits_deprecated_api_key():
    cfg = SonioxConfig(
        api_key="super-secret",
        model="stt-rt-v6",
        language_hints=["de", "en"],
        enable_speaker_diarization=True,
        enable_endpoint_detection=True,
        context="Vocalinux, Soniox",
    )
    payload = cfg.to_start_payload()
    assert "api_key" not in payload
    assert payload["model"] == DEFAULT_SONIOX_MODEL
    assert payload["audio_format"] == "pcm_s16le"
    assert payload["sample_rate"] == 16000
    assert payload["num_channels"] == 1
    assert payload["language_hints"] == ["de", "en"]
    assert payload["enable_speaker_diarization"] is True
    assert payload["enable_endpoint_detection"] is True
    assert payload["context"] == {"terms": ["Vocalinux", "Soniox"]}


def test_parse_soniox_message_splits_tokens_and_control_markers():
    event = parse_soniox_message(
        {
            "tokens": [
                {
                    "text": "Hello",
                    "is_final": True,
                    "start_ms": 100,
                    "duration_ms": 250,
                    "speaker": 1,
                    "language": "en",
                },
                {"text": " world", "is_final": False, "start_ms": 350, "end_ms": 500},
                {"text": "<end>", "is_final": True},
                {"text": "<fin>", "is_final": True},
            ],
            "finished": False,
        }
    )
    assert event.final_text == "Hello"
    assert event.non_final_text == " world"
    assert event.speaker == "1"
    assert event.language == "en"
    assert event.start_ms == 100
    assert event.end_ms == 500
    assert event.utterance_ended is True
    assert event.finalized is True
    assert event.finished is False
    assert len(event.raw_tokens) == 2


def test_format_soniox_error_includes_code_type_and_request_id():
    msg = format_soniox_error(
        {
            "error_code": 401,
            "error_type": "unauthenticated",
            "error_message": "Invalid API key",
            "request_id": "req-123",
        }
    )
    assert "401" in msg
    assert "unauthenticated" in msg
    assert "Invalid API key" in msg
    assert "req-123" in msg


def test_encode_ws_frame_masks_payload():
    frame = _encode_ws_frame(0x1, b"hello")
    assert frame[0] == 0x81
    assert frame[1] == (0x80 | 5)
    mask = frame[2:6]
    decoded = bytes(b ^ mask[i & 3] for i, b in enumerate(frame[6:]))
    assert decoded == b"hello"


def test_soniox_session_loopback_end_to_end():
    captured: dict[str, Any] = {"headers": "", "start": None, "audio": [], "controls": []}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def _serve() -> None:
        conn, _ = srv.accept()
        try:
            conn.settimeout(5.0)
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            req_text = req.decode("latin-1")
            captured["headers"] = req_text
            key = ""
            for line in req_text.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("latin-1")
            )

            # Read start payload
            op, data = _ws_server_recv(conn)
            assert op == 0x1
            captured["start"] = json.loads(data.decode("utf-8"))

            while True:
                op, data = _ws_server_recv(conn)
                if op == 0x8:
                    break
                if op == 0x2:
                    captured["audio"].append(data)
                    if len(data) == 0:
                        _ws_server_send(
                            conn,
                            0x1,
                            json.dumps(
                                {
                                    "tokens": [
                                        {"text": "Guten Tag", "is_final": True, "speaker": "1"},
                                        {"text": "<end>", "is_final": True},
                                    ],
                                    "finished": True,
                                }
                            ).encode("utf-8"),
                        )
                        break
                    _ws_server_send(
                        conn,
                        0x1,
                        json.dumps({"tokens": [{"text": "Gu", "is_final": False}]}).encode("utf-8"),
                    )
                elif op == 0x1:
                    msg = json.loads(data.decode("utf-8"))
                    captured["controls"].append(msg)
                    if msg.get("type") == "finalize":
                        _ws_server_send(
                            conn,
                            0x1,
                            json.dumps({"tokens": [{"text": "<fin>", "is_final": True}]}).encode(
                                "utf-8"
                            ),
                        )
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    events = []
    errors = []
    cfg = SonioxConfig(
        api_key="test-bearer-key",
        model="stt-rt-v6",
        endpoint_url=f"ws://127.0.0.1:{port}/transcribe-websocket",
        language_hints=["de"],
        enable_speaker_diarization=True,
    )
    session = SonioxRealtimeSession(cfg, on_event=events.append, on_error=errors.append)
    assert session.start(wait_connected=True, timeout=5.0) is True
    session.send_audio(b"\x01\x00" * 160)
    final_text = session.finish(wait_timeout=5.0)
    t.join(timeout=3.0)

    assert errors == []
    assert "Authorization: Bearer test-bearer-key" in captured["headers"]
    assert "api_key" not in captured["start"]
    assert captured["start"]["language_hints"] == ["de"]
    assert captured["controls"] == [{"type": "finalize"}]
    assert captured["audio"][-1] == b""
    assert final_text == "Guten Tag"
    assert any(ev.non_final_text == "Gu" for ev in events)
    assert any(ev.utterance_ended for ev in events)


def test_soniox_session_handles_http_401():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def _serve() -> None:
        conn, _ = srv.accept()
        try:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 11\r\n\r\nInvalid key")
        finally:
            conn.close()
            srv.close()

    threading.Thread(target=_serve, daemon=True).start()
    errors: list[str] = []
    session = SonioxRealtimeSession(
        SonioxConfig(
            api_key="bad-key",
            endpoint_url=f"ws://127.0.0.1:{port}/transcribe-websocket",
        ),
        on_error=errors.append,
    )
    assert session.start(wait_connected=True, timeout=5.0) is False
    session.close()
    assert errors and "401" in errors[0]


def test_soniox_engine_requires_api_key(monkeypatch):
    monkeypatch.delenv("SONIOX_API_KEY", raising=False)
    engine = SonioxEngine(api_key="")
    with pytest.raises(ValueError, match="Soniox API key"):
        engine.init()
    assert engine.is_ready() is False

    ok, msg = engine.test_connection()
    assert ok is False
    assert "API key" in msg


def test_recognition_manager_soniox_emit_dedup():
    from vocalinux.speech_recognition.recognition_manager import SpeechRecognitionManager

    with patch.dict("os.environ", {"SONIOX_API_KEY": "env-key"}):
        mgr = SpeechRecognitionManager(engine="soniox", model_size="tiny", language="de")
    assert mgr.model_ready is True

    emitted: list[str] = []
    partials: list[str] = []
    mgr.register_text_callback(emitted.append)
    mgr.register_partial_text_callback(partials.append)

    mgr._recognition_mode = "toggle"
    mgr._on_soniox_stream_event(
        parse_soniox_message({"tokens": [{"text": "Hallo", "is_final": True}]})
    )
    mgr._on_soniox_stream_event(
        parse_soniox_message(
            {"tokens": [{"text": " Welt", "is_final": True}, {"text": "<end>", "is_final": True}]}
        )
    )
    assert emitted == ["Hallo Welt"]
    assert partials[-1] == "Hallo Welt"
    assert mgr._soniox_pending_final == []
