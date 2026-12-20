"""Unit tests for audio source discovery/mixing, live subtitles, and screen recording."""

from __future__ import annotations

import json
import os
import time
from unittest.mock import patch

import numpy as np

from vocalinux.recording.audio_sources import (
    AudioSource,
    AudioSourceCapture,
    build_mix_source,
    compute_audio_level,
    mix_pcm_int16,
    parse_pactl_info,
    parse_pactl_sources,
    parse_pw_dump_sources,
)
from vocalinux.recording.subtitle_session import (
    SubtitleCue,
    SubtitleRecordingSession,
    TranscriptWriter,
    detect_screen_recorder_backend,
    format_srt,
    format_txt,
    format_vtt,
    mux_recording,
)
from vocalinux.ui.config_manager import DEFAULT_CONFIG, ConfigManager
from vocalinux.ui.subtitle_overlay import _format_elapsed, build_subtitle_markup


def test_parse_pactl_info_and_sources():
    info_out = """
Server String: /run/user/1000/pulse/native
Default Sink: alsa_output.pci-0000_00_1f.3.analog-stereo
Default Source: alsa_input.pci-0000_00_1f.3.analog-stereo
"""
    default_src, default_sink = parse_pactl_info(info_out)
    assert default_src == "alsa_input.pci-0000_00_1f.3.analog-stereo"
    assert default_sink == "alsa_output.pci-0000_00_1f.3.analog-stereo"

    sources_out = """
Source #42
    State: RUNNING
    Name: alsa_output.pci-0000_00_1f.3.analog-stereo.monitor
    Description: Monitor of Built-in Audio Analog Stereo
    Monitor of Sink: alsa_output.pci-0000_00_1f.3.analog-stereo
Source #43
    State: IDLE
    Name: alsa_input.pci-0000_00_1f.3.analog-stereo
    Description: Built-in Audio Analog Stereo
    Monitor of Sink: n/a
"""
    parsed = parse_pactl_sources(sources_out, default_src, default_sink)
    assert len(parsed) == 2
    assert parsed[0].kind == "monitor"
    assert parsed[0].is_default is True
    assert parsed[0].label.startswith("[System] ")
    assert parsed[1].kind == "microphone"
    assert parsed[1].is_default is True
    assert parsed[1].label.startswith("[Mic] ")

    mix = build_mix_source(parsed[1], parsed[0])
    assert mix.kind == "mix"
    assert mix.mic_ref == parsed[1].device_ref
    assert mix.monitor_ref == parsed[0].device_ref


def test_parse_pw_dump_sources():
    dump = json.dumps(
        [
            {
                "type": "PipeWire:Interface:Node",
                "info": {
                    "props": {
                        "media.class": "Audio/Source",
                        "node.name": "mic_node",
                        "node.description": "USB Mic",
                    }
                },
            },
            {
                "type": "PipeWire:Interface:Node",
                "info": {
                    "props": {
                        "media.class": "Audio/Sink",
                        "node.name": "spk_node",
                        "node.description": "Headphones",
                    }
                },
            },
        ]
    )
    sources = parse_pw_dump_sources(dump)
    assert len(sources) == 2
    assert sources[0].backend == "pipewire" and sources[0].kind == "microphone"
    assert sources[1].backend == "pipewire" and sources[1].kind == "monitor"


def test_mix_pcm_int16_clips_and_pads():
    a = np.array([25000, -25000, 1000], dtype=np.int16).tobytes()
    b = np.array([20000, -20000], dtype=np.int16).tobytes()
    mixed = np.frombuffer(mix_pcm_int16(a, b), dtype=np.int16)
    assert list(mixed) == [32767, -32768, 1000]
    assert compute_audio_level(b"\x00\x00" * 100) == 0.0
    assert compute_audio_level(a) > 0.0


def test_audio_source_capture_hot_switch():
    class FakeReader:
        def __init__(self, tag: bytes) -> None:
            self._tag = tag
            self._alive = False

        def start(self) -> None:
            self._alive = True

        def read_chunk(self, size: int = 2048) -> bytes:
            if not self._alive:
                return b""
            time.sleep(0.01)
            return self._tag * 64

        def stop(self) -> None:
            self._alive = False

    seen_chunks: list[bytes] = []
    switched_to: list[str] = []

    src_a = AudioSource(id="a", label="Mic A", kind="microphone", backend="pulse", device_ref="a")
    src_b = AudioSource(
        id="b", label="Monitor B", kind="monitor", backend="pulse", device_ref="b.monitor"
    )

    def _fake_build(backend: str, device_ref: str, is_monitor: bool = False):
        return FakeReader(b"\x01\x00" if device_ref == "a" else b"\x02\x00")

    with patch("vocalinux.recording.audio_sources._build_reader", side_effect=_fake_build):
        cap = AudioSourceCapture(
            source=src_a,
            on_chunk=seen_chunks.append,
            on_source_changed=lambda s: switched_to.append(s.id),
        )
        cap.start()
        time.sleep(0.05)
        cap.switch_source(src_b)
        time.sleep(0.05)
        cap.stop()

    assert switched_to == ["b"]
    assert any(c.startswith(b"\x01\x00") for c in seen_chunks)
    assert any(c.startswith(b"\x02\x00") for c in seen_chunks)


def test_transcript_writer_and_formats(tmp_path):
    writer = TranscriptWriter(include_speakers=True, max_cue_chars=50)
    writer.update(final_text="Hello ", speaker="1", start_ms=0, end_ms=500, elapsed_ms=500)
    writer.update(
        final_text="world!",
        non_final_text="next",
        speaker="1",
        start_ms=500,
        end_ms=1200,
        utterance_ended=True,
        elapsed_ms=1200,
    )
    # Speaker switch commits previous text cleanly
    writer.update(final_text="Hi there", speaker="2", start_ms=1500, end_ms=2200, elapsed_ms=2200)
    writer.update(final_text="All good", speaker="1", start_ms=2400, end_ms=3000, elapsed_ms=3000)
    writer.flush(elapsed_ms=3200)

    cues = writer.get_cues()
    assert len(cues) == 3
    assert cues[0].text == "Hello world!" and cues[0].speaker == "1"
    assert cues[1].text == "Hi there" and cues[1].speaker == "2"
    assert cues[2].text == "All good" and cues[2].speaker == "1"

    srt = format_srt(cues)
    vtt = format_vtt(cues)
    txt = format_txt(cues)
    assert "00:00:00,000 --> 00:00:01,200" in srt
    assert "[Speaker 1] Hello world!" in srt
    assert vtt.startswith("WEBVTT") and "<v Speaker 2>Hi there" in vtt
    assert "[00:00:02] [Speaker 1] All good" in txt

    srt_p, vtt_p, txt_p = writer.save(str(tmp_path / "demo"))
    assert srt_p and os.path.exists(srt_p)
    assert vtt_p and os.path.exists(vtt_p)
    assert txt_p and os.path.exists(txt_p)


def test_detect_screen_recorder_backend():
    with (
        patch.dict(
            "os.environ",
            {"WAYLAND_DISPLAY": "wayland-1", "XDG_SESSION_TYPE": "wayland"},
            clear=True,
        ),
        patch("vocalinux.recording.subtitle_session._gst_pipewire_available", return_value=True),
    ):
        backend, desc = detect_screen_recorder_backend()
        assert backend == "portal"
        assert "Portal" in desc

    with (
        patch.dict(
            "os.environ",
            {"WAYLAND_DISPLAY": "wayland-1", "XDG_SESSION_TYPE": "wayland"},
            clear=True,
        ),
        patch("vocalinux.recording.subtitle_session._gst_pipewire_available", return_value=False),
        patch(
            "shutil.which",
            side_effect=lambda name: "/bin/wf-recorder" if name == "wf-recorder" else None,
        ),
    ):
        backend, _ = detect_screen_recorder_backend()
        assert backend == "wf-recorder"

    with (
        patch.dict("os.environ", {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}, clear=True),
        patch("shutil.which", side_effect=lambda name: "/bin/ffmpeg" if name == "ffmpeg" else None),
    ):
        backend, _ = detect_screen_recorder_backend()
        assert backend == "x11"


def test_mux_recording_builds_container_args(tmp_path):
    video = tmp_path / "v.mkv"
    audio = tmp_path / "a.wav"
    subs = tmp_path / "s.srt"
    video.write_bytes(b"vid")
    audio.write_bytes(b"x" * 100)
    subs.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")

    with (
        patch("shutil.which", return_value="/bin/ffmpeg"),
        patch("subprocess.run") as mock_run,
    ):
        mock_run.return_value.returncode = 0
        ok, err = mux_recording(
            str(video), str(audio), str(subs), str(tmp_path / "out.mkv"), embed_subtitles=True
        )
        assert ok is True and err == ""
        cmd_mkv = mock_run.call_args.args[0]
        assert "-c:v" in cmd_mkv and "copy" in cmd_mkv
        assert "-c:s" in cmd_mkv and "srt" in cmd_mkv

        ok, _ = mux_recording(
            str(video), str(audio), str(subs), str(tmp_path / "out.mp4"), embed_subtitles=True
        )
        assert ok is True
        cmd_mp4 = mock_run.call_args.args[0]
        assert "libx264" in cmd_mp4
        assert "mov_text" in cmd_mp4


def test_subtitle_markup_escapes_html_and_formats_elapsed():
    cues = [SubtitleCue(index=1, start_ms=0, end_ms=1000, text="A < B & C", speaker="1")]
    markup = build_subtitle_markup(cues, "Final", "interim <word>", "2", show_speaker_labels=True)
    assert "A &lt; B &amp; C" in markup
    assert "interim &lt;word&gt;" in markup
    assert "[S2]" in markup
    assert _format_elapsed(65) == "01:05"
    assert _format_elapsed(3661) == "01:01:01"


def test_config_manager_removes_updates_and_adds_soniox_subtitle(tmp_path):
    assert "updates" not in DEFAULT_CONFIG
    assert "subtitle" in DEFAULT_CONFIG
    assert DEFAULT_CONFIG["speech_recognition"]["soniox_model"] == "stt-rt-v6"

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"updates": {"channel": "nightly"}, "speech_recognition": {}}))
    with (
        patch("vocalinux.ui.config_manager.CONFIG_DIR", str(tmp_path)),
        patch("vocalinux.ui.config_manager.CONFIG_FILE", str(cfg_file)),
    ):
        cm = ConfigManager()
        assert cm.get("speech_recognition", "soniox_model") == "stt-rt-v6"
        assert cm.get("subtitle", "container_format") == "mkv"


def test_subtitle_session_live_source_switch_and_save(tmp_path):
    class FakeEngine:
        engine = "whisper_cpp"

        def _transcribe_with_whispercpp(self, audio_buffer):
            return "Test transcript"

    class FakeCapture:
        def __init__(
            self, source, on_chunk=None, on_level=None, on_source_changed=None, on_error=None
        ):
            self.current_source = source
            self._on_chunk = on_chunk
            self._on_source_changed = on_source_changed

        def start(self):
            pass

        def pause(self):
            pass

        def resume(self):
            pass

        def switch_source(self, new_source):
            self.current_source = new_source
            if self._on_source_changed:
                self._on_source_changed(new_source)

        def stop(self):
            pass

    switched: list[str] = []
    with patch("vocalinux.recording.subtitle_session.AudioSourceCapture", FakeCapture):
        session = SubtitleRecordingSession(
            FakeEngine(),
            record_screen=False,
            output_dir=str(tmp_path),
            save_transcript=True,
            on_source_changed=lambda s: switched.append(s.id),
        )
        ok, err = session.start()
        assert ok is True and err == ""
        session._handle_transcriber_update(
            {
                "final_text": "Hello live captions",
                "non_final_text": "",
                "speaker": "1",
                "utterance_ended": True,
            }
        )
        new_src = AudioSource(
            id="pa:sink.monitor",
            label="[System] Speaker",
            kind="monitor",
            backend="pulse",
            device_ref="sink.monitor",
        )
        session.switch_audio_source(new_src)
        session.pause()
        session.resume()
        res = session.stop()

    assert switched == ["pa:sink.monitor"]
    assert res.cue_count == 1
    assert res.srt_path and os.path.exists(res.srt_path)
    assert res.vtt_path and os.path.exists(res.vtt_path)
    assert res.txt_path and os.path.exists(res.txt_path)


def test_ephemeral_live_subtitles_creates_no_files_or_dir(tmp_path):
    class FakeEngine:
        engine = "whisper_cpp"

        def _transcribe_with_whispercpp(self, audio_buffer):
            return "Ephemeral caption"

    class FakeCapture:
        def __init__(self, source, **_kwargs):
            self.current_source = source

        def start(self):
            pass

        def stop(self):
            pass

    missing_dir = tmp_path / "should_not_exist"
    seen_overlays: list[str] = []
    with patch("vocalinux.recording.subtitle_session.AudioSourceCapture", FakeCapture):
        session = SubtitleRecordingSession(
            FakeEngine(),
            record_screen=False,
            save_transcript=False,
            embed_subtitles=False,
            output_dir=str(missing_dir),
            on_subtitle=lambda cues, af, ai, _sp: seen_overlays.append(af or ai),
        )
        ok, err = session.start()
        assert ok is True and err == ""
        session._handle_transcriber_update(
            {
                "final_text": "Live only",
                "non_final_text": "preview",
                "speaker": "1",
                "utterance_ended": True,
            }
        )
        res = session.stop()

    assert not missing_dir.exists()
    assert res.video_path is None
    assert res.audio_path is None
    assert res.srt_path is None
    assert res.vtt_path is None
    assert res.txt_path is None
    assert res.cue_count == 1
    assert seen_overlays


def test_overlay_stopping_label_distinguishes_ephemeral_from_saving():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "vocalinux" / "ui" / "subtitle_overlay.py"
    ).read_text(encoding="utf-8")
    body = source.split("def update_status(")[1].split("\n    def ")[0]
    assert "… STOPPING" in body
    assert "… SAVING" in body
    assert "recording_screen or saving" in body


def test_filter_export_and_save_transcript(tmp_path):
    from vocalinux.recording.subtitle_session import (
        build_export_cues,
        filter_cues,
        save_transcript_to_path,
    )

    cues = [
        SubtitleCue(index=1, start_ms=1_000, end_ms=5_000, text="Opening remark", speaker="1"),
        SubtitleCue(index=2, start_ms=70_000, end_ms=75_000, text="Minute one update", speaker="2"),
        SubtitleCue(index=3, start_ms=125_000, end_ms=130_000, text="Latest hello", speaker="1"),
    ]

    assert len(filter_cues(cues, window_seconds=None)) == 3
    last_min = filter_cues(cues, window_seconds=60, now_ms=130_000)
    assert [c.index for c in last_min] == [2, 3]
    last_30s = filter_cues(cues, window_seconds=30, now_ms=130_000)
    assert [c.index for c in last_30s] == [3]
    matched_text = filter_cues(cues, search_query="OPENING")
    assert [c.index for c in matched_text] == [1]
    matched_speaker = filter_cues(cues, search_query="speaker 2")
    assert [c.index for c in matched_speaker] == [2]

    exported = build_export_cues(
        cues, active_final="Unfinished thought", active_speaker="2", elapsed_ms=135_000
    )
    assert len(exported) == 4
    assert exported[-1].text == "Unfinished thought"
    assert exported[-1].speaker == "2"

    txt_out = save_transcript_to_path(str(tmp_path / "t.txt"), exported)
    srt_out = save_transcript_to_path(str(tmp_path / "t.srt"), exported)
    vtt_out = save_transcript_to_path(str(tmp_path / "t.vtt"), exported)

    assert "Opening remark" in open(txt_out, encoding="utf-8").read()
    assert "Unfinished thought" in open(txt_out, encoding="utf-8").read()
    assert "00:02:05,000 --> 00:02:10,000" in open(srt_out, encoding="utf-8").read()
    assert open(vtt_out, encoding="utf-8").read().startswith("WEBVTT")


def test_transcript_panel_is_toggleable_detachable_and_savable():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "vocalinux" / "ui" / "subtitle_overlay.py"
    ).read_text(encoding="utf-8")
    assert "class TranscriptPanel" in source
    assert "TRANSCRIPT_WINDOWS" in source
    assert '"Last 1 min"' in source
    assert '"Detach"' in source
    assert '"Dock"' in source
    assert '"Save…"' in source
    assert '"live_tail_start"' in source
    assert "self.set_accept_focus(True)" in source
    assert "self._overlay.destroy_all()" in source


def test_transcript_panel_dark_mode_selection_css_and_feedback():
    from pathlib import Path

    from vocalinux.ui.subtitle_overlay import TRANSCRIPT_PANEL_CSS, _format_selection_status

    assert "textview.transcript-textview text selection" in TRANSCRIPT_PANEL_CSS
    assert "selection:focus" in TRANSCRIPT_PANEL_CSS
    assert "selection:backdrop" in TRANSCRIPT_PANEL_CSS
    assert ":focus-within" not in TRANSCRIPT_PANEL_CSS  # unsupported in GTK 3 CSS
    assert "#2563eb" in TRANSCRIPT_PANEL_CSS
    assert "#35629a" in TRANSCRIPT_PANEL_CSS
    assert "#ffffff" in TRANSCRIPT_PANEL_CSS

    assert _format_selection_status(0) == ""
    assert _format_selection_status(1) == "1 char selected"
    assert _format_selection_status(42) == "42 chars selected"

    source = (
        Path(__file__).resolve().parents[1] / "src" / "vocalinux" / "ui" / "subtitle_overlay.py"
    ).read_text(encoding="utf-8")
    panel_src = source.split("class TranscriptPanel(")[1].split("class SubtitleOverlay(")[0]
    assert "override_background_color" not in panel_src
    assert "override_color" not in panel_src
    assert "transcript-textview" in panel_src
    assert "notify::has-selection" in panel_src
    assert "Copied all" in panel_src
