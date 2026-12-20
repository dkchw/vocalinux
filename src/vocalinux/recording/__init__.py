"""Live subtitle, audio source capture, and screen recording support."""

from .audio_sources import AudioSource, AudioSourceCapture, list_audio_sources, mix_pcm_int16
from .subtitle_session import (
    SessionResult,
    SubtitleCue,
    SubtitleRecordingSession,
    TranscriptWriter,
    build_export_cues,
    detect_screen_recorder_backend,
    filter_cues,
    format_srt,
    format_txt,
    format_vtt,
    save_transcript_to_path,
)

__all__ = [
    "AudioSource",
    "AudioSourceCapture",
    "SessionResult",
    "SubtitleCue",
    "SubtitleRecordingSession",
    "TranscriptWriter",
    "build_export_cues",
    "detect_screen_recorder_backend",
    "filter_cues",
    "format_srt",
    "format_txt",
    "format_vtt",
    "list_audio_sources",
    "mix_pcm_int16",
    "save_transcript_to_path",
]
