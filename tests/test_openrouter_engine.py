"""Unit tests for the OpenRouter speech-to-text engine adapter and integration."""

from __future__ import annotations

import io
import wave
from unittest.mock import MagicMock, patch

from vocalinux.recording.subtitle_session import LiveTranscriber
from vocalinux.speech_recognition.engines.openrouter_engine import (
    DEFAULT_OPENROUTER_MODEL,
    OPENROUTER_KEY_CHECK_URL,
    OPENROUTER_MODEL_PRESETS,
    OPENROUTER_TRANSCRIPTIONS_URL,
    OpenRouterEngine,
    extract_openrouter_error,
    pcm_chunks_to_wav,
    resolve_openrouter_api_key,
    resolve_openrouter_language,
)


def test_openrouter_presets_and_key_resolution(monkeypatch):
    assert DEFAULT_OPENROUTER_MODEL == "openai/whisper-large-v3-turbo"
    assert OPENROUTER_MODEL_PRESETS == (
        "openai/whisper-large-v3-turbo",
        "qwen/qwen3-asr-1.7b",
    )

    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key-123")
    assert resolve_openrouter_api_key("") == "env-key-123"
    assert resolve_openrouter_api_key("  explicit-key  ") == "explicit-key"

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert resolve_openrouter_api_key("") == ""


def test_resolve_openrouter_language_and_wav_encoding():
    assert resolve_openrouter_language("auto") is None
    assert resolve_openrouter_language("") is None
    assert resolve_openrouter_language("en-us") == "en"
    assert resolve_openrouter_language("de") == "de"

    assert pcm_chunks_to_wav([]) == b""
    wav_bytes = pcm_chunks_to_wav([b"\x01\x00" * 160])
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 160


def test_openrouter_transcribe_posts_multipart_and_supports_qwen():
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"text": "Hello from OpenRouter"}
    mock_session = MagicMock()
    mock_session.post.return_value = mock_resp

    engine = OpenRouterEngine(
        api_key="sk-or-test",
        model="qwen/qwen3-asr-1.7b",
        language="en-us",
        prompt="Vocalinux, NixOS",
    )
    engine._session = mock_session

    result = engine.transcribe([b"\x02\x00" * 320])
    assert result == "Hello from OpenRouter"

    call = mock_session.post.call_args
    assert call.args[0] == OPENROUTER_TRANSCRIPTIONS_URL
    assert call.kwargs["headers"]["Authorization"] == "Bearer sk-or-test"
    assert call.kwargs["headers"]["X-OpenRouter-Title"] == "Vocalinux"
    assert call.kwargs["data"] == {
        "model": "qwen/qwen3-asr-1.7b",
        "response_format": "json",
        "language": "en",
        "prompt": "Vocalinux, NixOS",
    }
    assert call.kwargs["files"]["file"][0] == "audio.wav"
    assert call.kwargs["files"]["file"][2] == "audio/wav"


def test_openrouter_error_extraction_and_connection_test():
    err_resp = MagicMock(status_code=401, text="Unauthorized")
    err_resp.json.return_value = {"error": {"message": "Invalid API key"}}
    assert extract_openrouter_error(err_resp) == "OpenRouter HTTP 401: Invalid API key"

    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"data": {"label": "personal"}}
    mock_session = MagicMock()
    mock_session.get.return_value = ok_resp

    fake_requests = MagicMock(Session=MagicMock(return_value=mock_session))
    with patch.dict("sys.modules", {"requests": fake_requests}):
        engine = OpenRouterEngine(api_key="sk-or-test")
        ok, msg = engine.test_connection(timeout=5.0)

    assert ok is True
    assert "openai/whisper-large-v3-turbo" in msg
    assert "personal" in msg
    assert mock_session.get.call_args.args[0] == OPENROUTER_KEY_CHECK_URL
    mock_session.close.assert_called_once()

    missing = OpenRouterEngine(api_key="")
    with patch.dict("os.environ", {}, clear=True):
        ok, msg = missing.test_connection()
    assert ok is False
    assert "OPENROUTER_API_KEY" in msg


def test_live_transcriber_dispatches_openrouter():
    fake_engine = MagicMock()
    fake_engine.engine = "openrouter"
    fake_engine._transcribe_with_openrouter.return_value = "Chunked OpenRouter text"

    transcriber = LiveTranscriber(fake_engine, use_soniox=False)
    assert transcriber._transcribe_segment([b"\x00\x00" * 16]) == "Chunked OpenRouter text"
    fake_engine._transcribe_with_openrouter.assert_called_once()
