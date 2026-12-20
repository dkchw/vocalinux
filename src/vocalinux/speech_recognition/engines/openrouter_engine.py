"""OpenRouter speech-to-text engine adapter for Vocalinux.

Uses OpenRouter's OpenAI-compatible audio transcription endpoint:
``POST https://openrouter.ai/api/v1/audio/transcriptions``

Default model is ``openai/whisper-large-v3-turbo`` with
``qwen/qwen3-asr-1.7b`` as a lower-cost preset. Zero local models are
preloaded or downloaded. API keys can be configured in Settings or supplied
via the ``OPENROUTER_API_KEY`` environment variable.
"""

from __future__ import annotations

import io
import logging
import os
import time
import wave
from typing import Any, Optional

from ...utils.vosk_model_info import SUPPORTED_LANGUAGES

logger = logging.getLogger(__name__)

OPENROUTER_TRANSCRIPTIONS_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
OPENROUTER_KEY_CHECK_URL = "https://openrouter.ai/api/v1/auth/key"
DEFAULT_OPENROUTER_MODEL = "openai/whisper-large-v3-turbo"
OPENROUTER_MODEL_PRESETS: tuple[str, ...] = (
    "openai/whisper-large-v3-turbo",
    "qwen/qwen3-asr-1.7b",
)
OPENROUTER_SAMPLE_RATE = 16000
OPENROUTER_CHANNELS = 1
OPENROUTER_SAMPLE_WIDTH = 2


def resolve_openrouter_api_key(configured_key: str = "") -> str:
    """Return configured OpenRouter API key, falling back to ``OPENROUTER_API_KEY``."""
    key = (configured_key or "").strip()
    if key:
        return key
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def resolve_openrouter_language(language: str) -> Optional[str]:
    """Map a Vocalinux catalog language ID to an ISO-639-1 code for OpenRouter."""
    if not language or language == "auto":
        return None
    info = SUPPORTED_LANGUAGES.get(language)
    if isinstance(info, dict) and isinstance(info.get("whisper"), str):
        code = info["whisper"].strip()
        return code or None
    if "-" in language:
        return language.split("-", 1)[0].strip() or None
    return language.strip() or None


def pcm_chunks_to_wav(
    audio_buffer: list[bytes],
    *,
    sample_rate: int = OPENROUTER_SAMPLE_RATE,
    channels: int = OPENROUTER_CHANNELS,
    sample_width: int = OPENROUTER_SAMPLE_WIDTH,
) -> bytes:
    """Pack raw ``s16le`` PCM chunks into an in-memory WAV container."""
    pcm_data = b"".join(chunk for chunk in audio_buffer if chunk)
    if not pcm_data:
        return b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(sample_width)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_data)
    return buf.getvalue()


def extract_openrouter_error(response: Any) -> str:
    """Format a concise error message from an OpenRouter HTTP error response."""
    status = getattr(response, "status_code", "error")
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or "").strip()
            elif isinstance(err, str):
                detail = err.strip()
            elif payload.get("message"):
                detail = str(payload.get("message")).strip()
    except Exception:
        pass
    if not detail:
        detail = (getattr(response, "text", "") or "").strip()[:240]
    return f"OpenRouter HTTP {status}: {detail}" if detail else f"OpenRouter HTTP {status}"


class OpenRouterEngine:
    """Speech-to-text engine backed by OpenRouter's audio transcriptions API."""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_OPENROUTER_MODEL,
        language: str = "auto",
        prompt: str = "",
        endpoint_url: str = OPENROUTER_TRANSCRIPTIONS_URL,
        timeout: float = 30.0,
    ) -> None:
        self.api_key = api_key or ""
        self.model = (model or DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL
        self.language = language or "auto"
        self.prompt = (prompt or "").strip()
        self.endpoint_url = (endpoint_url or OPENROUTER_TRANSCRIPTIONS_URL).strip()
        self.timeout = float(timeout)
        self._session: Any = None
        self._ready = False

    @property
    def effective_api_key(self) -> str:
        """Resolve configured API key or ``OPENROUTER_API_KEY`` environment variable."""
        return resolve_openrouter_api_key(self.api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.effective_api_key}",
            "X-OpenRouter-Title": "Vocalinux",
        }

    def init(self) -> None:
        """Validate configuration and prepare a reusable HTTP session."""
        if not self.effective_api_key:
            self._ready = False
            raise ValueError(
                "OpenRouter API key is required. Enter it in Settings → Speech Model "
                "or set OPENROUTER_API_KEY."
            )
        import requests

        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
        self._session = requests.Session()
        self._ready = True
        logger.info(
            "Initialized OpenRouter STT engine (model=%s, endpoint=%s)",
            self.model,
            self.endpoint_url,
        )

    def transcribe(self, audio_buffer: list[bytes]) -> str:
        """Transcribe 16 kHz mono ``s16le`` PCM chunks via OpenRouter."""
        if not self.effective_api_key:
            logger.error(
                "OpenRouter API key missing. Set it in Settings → Speech Model "
                "or OPENROUTER_API_KEY."
            )
            return ""
        wav_bytes = pcm_chunks_to_wav(audio_buffer)
        if not wav_bytes:
            return ""

        if self._session is None:
            import requests

            self._session = requests.Session()

        data: dict[str, str] = {
            "model": self.model,
            "response_format": "json",
        }
        lang = resolve_openrouter_language(self.language)
        if lang:
            data["language"] = lang
        if self.prompt:
            data["prompt"] = self.prompt

        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        audio_s = max(0, len(wav_bytes) - 44) / float(
            OPENROUTER_SAMPLE_RATE * OPENROUTER_CHANNELS * OPENROUTER_SAMPLE_WIDTH
        )
        t0 = time.perf_counter()
        try:
            response = self._session.post(
                self.endpoint_url,
                headers=self._headers(),
                files=files,
                data=data,
                timeout=self.timeout,
            )
        except Exception as exc:
            logger.error("OpenRouter request failed after %.3fs: %s", time.perf_counter() - t0, exc)
            return ""
        rtt_s = time.perf_counter() - t0

        if response.status_code != 200:
            logger.error("%s (rtt=%.3fs)", extract_openrouter_error(response), rtt_s)
            return ""

        try:
            payload = response.json()
        except ValueError as exc:
            logger.error("OpenRouter returned invalid JSON after %.3fs: %s", rtt_s, exc)
            return ""

        if not isinstance(payload, dict):
            return ""
        raw_usage = payload.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        cost = usage.get("cost")
        headers = getattr(response, "headers", None)
        gen_id = headers.get("X-Generation-Id", "") if headers is not None else ""
        logger.info(
            "OpenRouter STT ok (model=%s, audio=%.2fs, rtt=%.3fs, cost=%s%s)",
            self.model,
            audio_s,
            rtt_s,
            f"${cost:.6f}" if isinstance(cost, (int, float)) else "n/a",
            f", id={gen_id}" if gen_id else "",
        )
        text = payload.get("text")
        return text if isinstance(text, str) else ""

    def test_connection(self, timeout: float = 8.0) -> tuple[bool, str]:
        """Verify the configured OpenRouter API key against ``/api/v1/auth/key``."""
        if not self.effective_api_key:
            return (
                False,
                "Missing OpenRouter API key. Enter it above or set OPENROUTER_API_KEY.",
            )
        import requests

        session = requests.Session()
        try:
            response = session.get(
                OPENROUTER_KEY_CHECK_URL,
                headers=self._headers(),
                timeout=timeout,
            )
            if response.status_code == 200:
                label = ""
                try:
                    data = response.json().get("data", {})
                    if isinstance(data, dict) and data.get("label"):
                        label = f" — key: {data['label']}"
                except Exception:
                    pass
                return True, f"Connected to OpenRouter ({self.model}){label}"
            return False, extract_openrouter_error(response)
        except Exception as exc:
            return False, f"Connection failed: {exc}"
        finally:
            session.close()

    def cleanup(self) -> None:
        """Close the reusable HTTP session."""
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
        self._ready = False
