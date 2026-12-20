"""Live subtitle, audio source capture, and screen recording support."""

from .audio_sources import AudioSource, AudioSourceCapture, list_audio_sources, mix_pcm_int16
from .subtitle_session import (
    SessionResult,
    SubtitleCue,
    SubtitleRecordingSession,
    TranscriptWriter,
    detect_screen_recorder_backend,
    format_srt,
    format_txt,
    format_vtt,
)

__all__ = [
    "AudioSource",
    "AudioSourceCapture",
    "SessionResult",
    "SubtitleCue",
    "SubtitleRecordingSession",
    "TranscriptWriter",
    "detect_screen_recorder_backend",
    "format_srt",
    "format_txt",
    "format_vtt",
    "list_audio_sources",
    "mix_pcm_int16",
]
