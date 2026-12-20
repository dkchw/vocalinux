"""Tests for adaptive noise-floor VAD, line-break cleanup, and unified voice commands."""

from __future__ import annotations

from pathlib import Path

from vocalinux.speech_recognition.adaptive_vad import AdaptiveAmplitudeVAD
from vocalinux.speech_recognition.command_processor import (
    CommandProcessor,
    build_command_catalog,
    decode_command_replacement,
    encode_command_replacement,
)
from vocalinux.ui.config_manager import DEFAULT_CONFIG


def test_default_turn_taking_and_command_config():
    sr = DEFAULT_CONFIG["speech_recognition"]
    assert sr["engine"] == "openrouter"
    assert sr["vad_backend"] == "silero"
    assert sr["silence_timeout"] == 0.8
    assert sr["custom_voice_commands"] == {}
    assert sr["disabled_voice_commands"] == []


def test_adaptive_vad_handles_fan_noise_clicks_and_immediate_speech():
    vad = AdaptiveAmplitudeVAD(calibration_chunks=5)
    # Steady fan hum around 180 int16 should calibrate and stay silent.
    for _ in range(12):
        is_speech, threshold = vad.process_volume(180.0, sensitivity=3)
        assert is_speech is False
    assert threshold >= 450.0

    # One isolated keyboard click barely above threshold is rejected.
    is_speech, _ = vad.process_volume(threshold + 20.0, sensitivity=3)
    assert is_speech is False

    # Two consecutive chunks above threshold confirm speech.
    vad.process_volume(threshold + 40.0, sensitivity=3)
    is_speech, _ = vad.process_volume(threshold + 40.0, sensitivity=3)
    assert is_speech is True

    # Loud speech on chunk 1 must not poison the noise floor.
    fresh = AdaptiveAmplitudeVAD(calibration_chunks=5)
    for _ in range(10):
        is_speech, _ = fresh.process_volume(20000.0, sensitivity=3)
        assert is_speech is True
    assert fresh.noise_floor <= 1200.0


def test_line_break_commands_and_cloud_punctuation_cleanup():
    cp = CommandProcessor(language="auto")
    assert cp.process_text("Hello. New line. World") == ("Hello.\nWorld", [])
    assert cp.process_text("Hello, down line, world") == ("Hello\nworld", [])
    assert cp.process_text("Hello, blank line, world") == ("Hello\n\nworld", [])
    assert cp.process_text("Down line.") == ("\n", [])
    assert cp.process_text("Blank line!") == ("\n\n", [])
    assert cp.process_text("Next line") == ("\n", [])
    assert cp.process_text("Empty line") == ("\n\n", [])
    assert cp.process_text("Line break.") == ("\n", [])


def test_custom_voice_commands_edit_disable_and_catalog():
    assert encode_command_replacement("Best,\nKevin\t!") == r"Best,\nKevin\t!"
    assert decode_command_replacement(r"Best,\nKevin\t!") == "Best,\nKevin\t!"

    cp = CommandProcessor(
        language="en-us",
        custom_commands={"new line": "\n\n", "my sig": "Best regards,\nKevin"},
        disabled_commands=["period"],
    )
    assert cp.process_text("Hello new line world") == ("Hello\n\nworld", [])
    assert cp.process_text("Thanks my sig.") == ("Thanks Best regards,\nKevin.", [])
    assert cp.process_text("keep period word") == ("keep period word", [])

    catalog = build_command_catalog(
        "en-us",
        custom_commands={"new line": "\n\n", "my sig": "Best regards,\nKevin"},
        disabled_commands=["period"],
    )
    by_phrase = {entry["phrase"]: entry for entry in catalog}
    assert by_phrase["new line"]["source"] == "edited"
    assert by_phrase["my sig"]["source"] == "custom"
    assert by_phrase["period"]["source"] == "default"
    assert by_phrase["period"]["enabled"] is False
    assert by_phrase["blank line"]["source"] == "default"
    assert by_phrase["blank line"]["enabled"] is True


def test_settings_dialog_exposes_vad_backend_short_timeout_and_command_editor():
    src = (
        Path(__file__).resolve().parents[1] / "src" / "vocalinux" / "ui" / "settings_dialog.py"
    ).read_text(encoding="utf-8")
    assert "self.vad_backend_combo" in src
    assert "Gtk.SpinButton.new_with_range(0.2, 5.0, 0.1)" in src
    assert "def _build_voice_commands_editor_section(" in src
    assert "self.voice_cmd_listbox" in src
