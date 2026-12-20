"""Live subtitle cue management, transcript export, and screen recording session.

Coordinates:
- :class:`AudioSourceCapture` (hot-swappable mic, system monitor, or mixed PCM)
- :class:`LiveTranscriber` (Soniox true WebSocket streaming or chunked local STT)
- :class:`TranscriptWriter` (``.srt``, ``.vtt``, and ``.txt`` with timestamps)
- Screen recording backends:
  - Wayland ``xdg-desktop-portal`` ScreenCast + PipeWire + GStreamer
    (works on KDE Plasma Wayland, GNOME Wayland, Hyprland, and Sway)
  - ``wf-recorder`` fallback for wlroots compositors
  - ``ffmpeg`` ``x11grab`` for X11 sessions
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import uuid
import wave
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional, Protocol

from ..speech_recognition.engines.soniox_engine import SonioxRealtimeSession, SonioxTranscriptEvent
from ..utils.host_process import host_env
from .audio_sources import (
    CAPTURE_CHANNELS,
    CAPTURE_SAMPLE_RATE,
    CAPTURE_SAMPLE_WIDTH,
    AudioSource,
    AudioSourceCapture,
    default_audio_source,
)

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = os.path.join(os.path.expanduser("~"), "Videos", "Vocalinux")


class ScreenRecorderBackend(Protocol):
    """Minimal contract for platform screen-recording backends."""

    name: str

    def start(self, output_path: str, fps: int = 30) -> tuple[bool, str]:
        """Start recording video to ``output_path``."""
        ...

    def stop(self) -> None:
        """Stop recording and finalize the output container."""
        ...


@dataclass
class SubtitleCue:
    """One finalized subtitle segment with millisecond timestamps."""

    index: int
    start_ms: int
    end_ms: int
    text: str
    speaker: Optional[str] = None


@dataclass
class SessionResult:
    """Artifacts and summary returned after a subtitle/recording session stops."""

    video_path: Optional[str] = None
    audio_path: Optional[str] = None
    srt_path: Optional[str] = None
    vtt_path: Optional[str] = None
    txt_path: Optional[str] = None
    duration_s: float = 0.0
    cue_count: int = 0
    warnings: list[str] = field(default_factory=list)


def format_timestamp_srt(ms: int) -> str:
    """Format milliseconds as ``HH:MM:SS,mmm`` (SubRip)."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_timestamp_vtt(ms: int) -> str:
    """Format milliseconds as ``HH:MM:SS.mmm`` (WebVTT)."""
    return format_timestamp_srt(ms).replace(",", ".")


def format_timestamp_txt(ms: int) -> str:
    """Format milliseconds as ``HH:MM:SS`` (plain text transcript)."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, seconds = divmod(rem, 60_000)
    return f"{hours:02d}:{minutes:02d}:{seconds // 1_000:02d}"


def _speaker_prefix(speaker: Optional[str], include_speakers: bool) -> str:
    if not include_speakers or not speaker:
        return ""
    label = speaker if speaker.lower().startswith("speaker") else f"Speaker {speaker}"
    return f"[{label}] "


def format_srt(cues: list[SubtitleCue], include_speakers: bool = True) -> str:
    """Serialize subtitle cues into SubRip (``.srt``) format."""
    blocks: list[str] = []
    for idx, cue in enumerate(cues, start=1):
        start = format_timestamp_srt(cue.start_ms)
        end = format_timestamp_srt(max(cue.end_ms, cue.start_ms + 250))
        prefix = _speaker_prefix(cue.speaker, include_speakers)
        blocks.append(f"{idx}\n{start} --> {end}\n{prefix}{cue.text.strip()}")
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def format_vtt(cues: list[SubtitleCue], include_speakers: bool = True) -> str:
    """Serialize subtitle cues into WebVTT (``.vtt``) format."""
    blocks: list[str] = ["WEBVTT"]
    for cue in cues:
        start = format_timestamp_vtt(cue.start_ms)
        end = format_timestamp_vtt(max(cue.end_ms, cue.start_ms + 250))
        text = cue.text.strip()
        if include_speakers and cue.speaker:
            label = (
                cue.speaker
                if cue.speaker.lower().startswith("speaker")
                else f"Speaker {cue.speaker}"
            )
            body = f"<v {label}>{text}"
        else:
            body = text
        blocks.append(f"{start} --> {end}\n{body}")
    return "\n\n".join(blocks) + "\n"


def format_txt(cues: list[SubtitleCue], include_speakers: bool = True) -> str:
    """Serialize subtitle cues into a readable timestamped plain-text transcript."""
    lines: list[str] = []
    for cue in cues:
        stamp = format_timestamp_txt(cue.start_ms)
        prefix = _speaker_prefix(cue.speaker, include_speakers)
        lines.append(f"[{stamp}] {prefix}{cue.text.strip()}")
    return ("\n".join(lines) + "\n") if lines else ""


def filter_cues(
    cues: list[SubtitleCue],
    *,
    window_seconds: Optional[int] = None,
    now_ms: Optional[int] = None,
    search_query: str = "",
) -> list[SubtitleCue]:
    """Return cues matching an optional trailing time window and search query."""
    result = cues
    if window_seconds is not None and window_seconds > 0:
        if now_ms is not None:
            ref_ms = int(now_ms)
        elif cues:
            ref_ms = max(cue.end_ms for cue in cues)
        else:
            ref_ms = 0
        cutoff_ms = max(0, ref_ms - int(window_seconds) * 1000)
        result = [cue for cue in result if cue.end_ms >= cutoff_ms]

    query = (search_query or "").strip().casefold()
    if query:
        result = [
            cue
            for cue in result
            if query in cue.text.casefold()
            or (cue.speaker is not None and query in f"speaker {cue.speaker}".casefold())
        ]
    return list(result)


def build_export_cues(
    cues: list[SubtitleCue],
    active_final: str = "",
    active_speaker: Optional[str] = None,
    elapsed_ms: int = 0,
) -> list[SubtitleCue]:
    """Return all finalized cues plus any pending finalized text line."""
    export = list(cues)
    tail = (active_final or "").strip()
    if tail:
        start_ms = export[-1].end_ms if export else max(0, int(elapsed_ms) - 1000)
        end_ms = max(int(elapsed_ms), start_ms + 300)
        export.append(
            SubtitleCue(
                index=len(export) + 1,
                start_ms=start_ms,
                end_ms=end_ms,
                text=tail,
                speaker=active_speaker,
            )
        )
    return export


def save_transcript_to_path(
    path: str,
    cues: list[SubtitleCue],
    *,
    include_speakers: bool = True,
) -> str:
    """Write ``cues`` to ``path`` choosing format from extension (``.srt``, ``.vtt``, or ``.txt``)."""
    lower = path.lower()
    if lower.endswith(".srt"):
        content = format_srt(cues, include_speakers=include_speakers)
    elif lower.endswith(".vtt"):
        content = format_vtt(cues, include_speakers=include_speakers)
    else:
        content = format_txt(cues, include_speakers=include_speakers)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


class TranscriptWriter:
    """Thread-safe accumulator for live subtitle cues and transcript exports."""

    def __init__(self, include_speakers: bool = True, max_cue_chars: int = 120) -> None:
        self.include_speakers = include_speakers
        self.max_cue_chars = max(40, int(max_cue_chars))
        self._lock = threading.Lock()
        self._cues: list[SubtitleCue] = []
        self._active_final = ""
        self._active_interim = ""
        self._active_speaker: Optional[str] = None
        self._active_start_ms: Optional[int] = None
        self._active_end_ms: Optional[int] = None

    def reset(self) -> None:
        """Clear all cues and active line state."""
        with self._lock:
            self._cues.clear()
            self._active_final = ""
            self._active_interim = ""
            self._active_speaker = None
            self._active_start_ms = None
            self._active_end_ms = None

    def _commit_active_locked(self, fallback_end_ms: int) -> Optional[SubtitleCue]:
        text = self._active_final.strip()
        if not text:
            self._active_final = ""
            self._active_start_ms = None
            self._active_end_ms = None
            return None
        start_ms = (
            self._active_start_ms
            if self._active_start_ms is not None
            else max(0, fallback_end_ms - 1000)
        )
        end_ms = self._active_end_ms if self._active_end_ms is not None else fallback_end_ms
        if end_ms <= start_ms:
            end_ms = start_ms + 300
        cue = SubtitleCue(
            index=len(self._cues) + 1,
            start_ms=start_ms,
            end_ms=end_ms,
            text=text,
            speaker=self._active_speaker,
        )
        self._cues.append(cue)
        self._active_final = ""
        self._active_start_ms = None
        self._active_end_ms = None
        return cue

    def update(
        self,
        *,
        final_text: str = "",
        non_final_text: str = "",
        speaker: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        utterance_ended: bool = False,
        elapsed_ms: int = 0,
    ) -> list[SubtitleCue]:
        """Apply one transcription event and return any newly finalized cues."""
        committed: list[SubtitleCue] = []
        with self._lock:
            if final_text:
                # Start a new cue if the speaker switched mid-line.
                if (
                    speaker is not None
                    and self._active_speaker is not None
                    and speaker != self._active_speaker
                    and self._active_final.strip()
                ):
                    cue = self._commit_active_locked(
                        start_ms if start_ms is not None else elapsed_ms
                    )
                    if cue is not None:
                        committed.append(cue)

                if self._active_start_ms is None:
                    self._active_start_ms = start_ms if start_ms is not None else elapsed_ms
                if speaker is not None:
                    self._active_speaker = speaker
                if end_ms is not None:
                    self._active_end_ms = end_ms
                else:
                    self._active_end_ms = elapsed_ms

                self._active_final += final_text

                # Wrap long continuous speech at a natural space or sentence boundary.
                if len(self._active_final.strip()) >= self.max_cue_chars and any(
                    final_text.endswith(ch) for ch in (" ", ".", "?", "!", ",", ";")
                ):
                    cue = self._commit_active_locked(elapsed_ms)
                    if cue is not None:
                        committed.append(cue)

            self._active_interim = non_final_text or ""
            if speaker is not None and not self._active_final.strip():
                self._active_speaker = speaker

            if utterance_ended and self._active_final.strip():
                cue = self._commit_active_locked(elapsed_ms)
                if cue is not None:
                    committed.append(cue)
                self._active_interim = ""

        return committed

    def flush(self, elapsed_ms: int = 0) -> Optional[SubtitleCue]:
        """Commit any pending finalized text as a subtitle cue."""
        with self._lock:
            self._active_interim = ""
            return self._commit_active_locked(elapsed_ms)

    def get_cues(self) -> list[SubtitleCue]:
        """Return a snapshot copy of finalized cues."""
        with self._lock:
            return list(self._cues)

    def get_display_snapshot(self) -> tuple[list[SubtitleCue], str, str, Optional[str]]:
        """Return ``(all_cues, active_final, active_interim, active_speaker)``."""
        with self._lock:
            return (
                list(self._cues),
                self._active_final.strip(),
                self._active_interim.strip(),
                self._active_speaker,
            )

    def save(self, base_path: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Write ``.srt``, ``.vtt``, and ``.txt`` next to ``base_path``."""
        with self._lock:
            cues = list(self._cues)
        if not cues:
            return None, None, None
        os.makedirs(os.path.dirname(base_path) or ".", exist_ok=True)
        srt_path = f"{base_path}.srt"
        vtt_path = f"{base_path}.vtt"
        txt_path = f"{base_path}.txt"
        with open(srt_path, "w", encoding="utf-8") as fh:
            fh.write(format_srt(cues, include_speakers=self.include_speakers))
        with open(vtt_path, "w", encoding="utf-8") as fh:
            fh.write(format_vtt(cues, include_speakers=self.include_speakers))
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(format_txt(cues, include_speakers=self.include_speakers))
        return srt_path, vtt_path, txt_path


def _is_wayland_session() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    )


def _gst_pipewire_available() -> bool:
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        if not Gst.is_initialized():
            Gst.init(None)
        return Gst.ElementFactory.find("pipewiresrc") is not None
    except Exception:
        return False


def detect_screen_recorder_backend() -> tuple[Optional[str], str]:
    """Detect the best screen recording backend for the current desktop session."""
    if _is_wayland_session():
        if _gst_pipewire_available():
            return "portal", "Wayland ScreenCast Portal (KDE/GNOME/Hyprland/Sway) via GStreamer"
        if shutil.which("wf-recorder"):
            return "wf-recorder", "wf-recorder (wlroots Wayland)"
        if os.environ.get("DISPLAY") and shutil.which("ffmpeg"):
            return "x11", "ffmpeg x11grab (XWayland fallback — may show black screen on Wayland)"
        return (
            None,
            "No Wayland screen recorder found (install GStreamer + pipewiresrc or wf-recorder)",
        )

    if os.environ.get("DISPLAY") and shutil.which("ffmpeg"):
        return "x11", "ffmpeg x11grab (X11)"
    if _gst_pipewire_available():
        return "portal", "Desktop ScreenCast Portal via GStreamer"
    return None, "No screen recorder found (install ffmpeg or GStreamer + pipewiresrc)"


class PortalScreenRecorder:
    """Wayland/desktop screen recorder using ``org.freedesktop.portal.ScreenCast`` + GStreamer."""

    name = "portal"

    def __init__(self) -> None:
        self._bus = None
        self._session_handle: Optional[str] = None
        self._pw_fd: Optional[int] = None
        self._pipeline = None

    def _call_portal_request(
        self,
        bus: Any,
        proxy: Any,
        method_name: str,
        args_variant: Any,
        token: str,
        timeout_s: float = 120.0,
    ) -> tuple[Optional[int], dict[str, Any]]:
        from gi.repository import GLib

        sender = bus.get_unique_name().lstrip(":").replace(".", "_")
        expected_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        ctx = GLib.MainContext.new()
        result: dict[str, Any] = {"code": None, "results": {}}
        done = threading.Event()

        def _on_response(_conn, _sender, _obj_path, _iface, _signal, params) -> None:
            code, res_dict = params.unpack()
            result["code"] = int(code)
            result["results"] = res_dict or {}
            done.set()

        ctx.push_thread_default()
        sub_id = bus.signal_subscribe(
            "org.freedesktop.portal.Desktop",
            "org.freedesktop.portal.Request",
            "Response",
            expected_path,
            None,
            0,
            _on_response,
        )
        try:
            proxy.call_sync(method_name, args_variant, 0, 30_000, None)
            deadline = time.monotonic() + timeout_s
            while not done.is_set() and time.monotonic() < deadline:
                ctx.iteration(False)
                if not done.is_set():
                    time.sleep(0.02)
        finally:
            bus.signal_unsubscribe(sub_id)
            ctx.pop_thread_default()
        return result["code"], result["results"]

    def _choose_encoder_chain(self, Gst: Any) -> str:
        if Gst.ElementFactory.find("x264enc") is not None:
            h264parse = " ! h264parse" if Gst.ElementFactory.find("h264parse") else ""
            return (
                "videoconvert ! video/x-raw,format=I420 ! "
                "x264enc tune=zerolatency speed-preset=veryfast bitrate=4500"
                f"{h264parse}"
            )
        if Gst.ElementFactory.find("openh264enc") is not None:
            h264parse = " ! h264parse" if Gst.ElementFactory.find("h264parse") else ""
            return (
                "videoconvert ! video/x-raw,format=I420 ! "
                f"openh264enc bitrate=4500000{h264parse}"
            )
        if Gst.ElementFactory.find("vp8enc") is not None:
            return "videoconvert ! vp8enc deadline=1 cpu-used=8 target-bitrate=4500000"
        raise RuntimeError(
            "No usable GStreamer video encoder found (need x264enc, openh264enc, or vp8enc)"
        )

    def start(self, output_path: str, fps: int = 30) -> tuple[bool, str]:
        """Prompt the user for a monitor/window via the desktop portal and start recording."""
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gio, GLib, Gst

            if not Gst.is_initialized():
                Gst.init(None)

            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._bus = bus
            proxy = Gio.DBusProxy.new_sync(
                bus,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.portal.ScreenCast",
                None,
            )

            # 1. CreateSession
            req_token = f"vocalinux_{uuid.uuid4().hex[:8]}"
            sess_token = f"vocalinux_sess_{uuid.uuid4().hex[:8]}"
            code, res = self._call_portal_request(
                bus,
                proxy,
                "CreateSession",
                GLib.Variant(
                    "(a{sv})",
                    (
                        {
                            "handle_token": GLib.Variant("s", req_token),
                            "session_handle_token": GLib.Variant("s", sess_token),
                        },
                    ),
                ),
                req_token,
                timeout_s=30.0,
            )
            if code != 0 or not res.get("session_handle"):
                return False, "Could not create ScreenCast portal session."
            self._session_handle = str(res["session_handle"])

            # 2. SelectSources (Monitor | Window, embedded cursor)
            sel_token = f"vocalinux_{uuid.uuid4().hex[:8]}"
            code, _ = self._call_portal_request(
                bus,
                proxy,
                "SelectSources",
                GLib.Variant(
                    "(oa{sv})",
                    (
                        self._session_handle,
                        {
                            "handle_token": GLib.Variant("s", sel_token),
                            "types": GLib.Variant("u", 3),  # 1=Monitor | 2=Window
                            "multiple": GLib.Variant("b", False),
                            "cursor_mode": GLib.Variant("u", 2),  # Embedded cursor
                        },
                    ),
                ),
                sel_token,
                timeout_s=30.0,
            )
            if code != 0:
                self.stop()
                return False, "ScreenCast source selection failed or was cancelled."

            # 3. Start (opens native KDE/GNOME picker)
            start_token = f"vocalinux_{uuid.uuid4().hex[:8]}"
            code, start_res = self._call_portal_request(
                bus,
                proxy,
                "Start",
                GLib.Variant(
                    "(osa{sv})",
                    (
                        self._session_handle,
                        "",
                        {"handle_token": GLib.Variant("s", start_token)},
                    ),
                ),
                start_token,
                timeout_s=120.0,
            )
            if code != 0:
                self.stop()
                return False, "Screen recording cancelled."
            streams = start_res.get("streams") or []
            if not streams:
                self.stop()
                return False, "No screen stream was selected."
            node_id = int(streams[0][0])

            # 4. OpenPipeWireRemote -> raw fd
            _out_var, fd_list = proxy.call_with_unix_fd_list_sync(
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (self._session_handle, {})),
                Gio.DBusCallFlags.NONE,
                30_000,
                None,
                None,
            )
            if fd_list is None or fd_list.get_length() == 0:
                self.stop()
                return False, "Portal did not return a PipeWire file descriptor."
            pw_fd = fd_list.get(0)
            self._pw_fd = pw_fd

            # 5. Start GStreamer pipeline
            encoder = self._choose_encoder_chain(Gst)
            escaped_out = output_path.replace('"', '\\"')
            rate_cap = f" ! videorate ! video/x-raw,framerate={int(fps)}/1" if fps > 0 else ""
            pipeline_desc = (
                f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true keepalive-time=1000"
                f'{rate_cap} ! queue ! {encoder} ! matroskamux ! filesink location="{escaped_out}"'
            )
            logger.info("Starting GStreamer pipeline: %s", pipeline_desc)
            pipeline = Gst.parse_launch(pipeline_desc)
            self._pipeline = pipeline
            ret = pipeline.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                self.stop()
                return False, "GStreamer pipeline failed to start recording."
            return True, ""
        except Exception as exc:
            logger.error("Portal screen recording failed: %s", exc, exc_info=True)
            self.stop()
            return False, str(exc)

    def stop(self) -> None:
        """Send EOS to finalize MKV headers and close portal session + PipeWire fd."""
        pipeline = self._pipeline
        self._pipeline = None
        if pipeline is not None:
            try:
                from gi.repository import Gst

                pipeline.send_event(Gst.Event.new_eos())
                bus = pipeline.get_bus()
                if bus is not None:
                    bus.timed_pop_filtered(
                        5 * Gst.SECOND,
                        Gst.MessageType.EOS | Gst.MessageType.ERROR,
                    )
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                logger.debug("Error stopping GStreamer pipeline", exc_info=True)

        if self._pw_fd is not None:
            try:
                os.close(self._pw_fd)
            except OSError:
                pass
            self._pw_fd = None

        if self._bus is not None and self._session_handle:
            try:
                from gi.repository import Gio

                sess_proxy = Gio.DBusProxy.new_sync(
                    self._bus,
                    Gio.DBusProxyFlags.NONE,
                    None,
                    "org.freedesktop.portal.Desktop",
                    self._session_handle,
                    "org.freedesktop.portal.Session",
                    None,
                )
                sess_proxy.call_sync("Close", None, 0, 5_000, None)
            except Exception:
                pass
        self._session_handle = None
        self._bus = None


class WlrootsScreenRecorder:
    """wlroots Wayland fallback recorder using ``wf-recorder``."""

    name = "wf-recorder"

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen[bytes]] = None

    def start(self, output_path: str, fps: int = 30) -> tuple[bool, str]:
        if not shutil.which("wf-recorder"):
            return False, "wf-recorder is not installed."
        cmd = ["wf-recorder", "-f", output_path, "-y"]
        if fps > 0:
            cmd.extend(["-r", str(int(fps))])
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=host_env(),
            )
            time.sleep(0.3)
            if self._proc.poll() is not None:
                err = ""
                if self._proc.stderr is not None:
                    err = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                return False, err or "wf-recorder exited immediately."
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
        except OSError:
            pass


class X11ScreenRecorder:
    """X11 screen recorder using ``ffmpeg -f x11grab``."""

    name = "x11"

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen[bytes]] = None

    def start(self, output_path: str, fps: int = 30) -> tuple[bool, str]:
        if not shutil.which("ffmpeg"):
            return False, "ffmpeg is not installed."
        display = os.environ.get("DISPLAY", ":0")
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "x11grab",
            "-framerate",
            str(max(1, int(fps))),
            "-i",
            display,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            output_path,
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=host_env(),
            )
            time.sleep(0.4)
            if self._proc.poll() is not None:
                err = ""
                if self._proc.stderr is not None:
                    err = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                return False, err or "ffmpeg x11grab exited immediately."
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            proc.wait(timeout=6.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except OSError:
                    pass


def _create_screen_recorder(backend_id: str) -> ScreenRecorderBackend:
    if backend_id == "portal":
        return PortalScreenRecorder()
    if backend_id == "wf-recorder":
        return WlrootsScreenRecorder()
    if backend_id == "x11":
        return X11ScreenRecorder()
    raise ValueError(f"Unsupported screen recorder backend: {backend_id}")


def mux_recording(
    video_path: str,
    audio_wav_path: Optional[str],
    srt_path: Optional[str],
    output_path: str,
    *,
    embed_subtitles: bool = True,
) -> tuple[bool, str]:
    """Mux recorded video, wall-clock-synced WAV audio, and optional SRT track."""
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg not found; keeping separate video, audio, and subtitle files."
    if not os.path.exists(video_path):
        return False, f"Recorded video file missing: {video_path}"

    is_mp4 = output_path.lower().endswith(".mp4")
    cmd = ["ffmpeg", "-y", "-i", video_path]
    has_audio = bool(
        audio_wav_path and os.path.exists(audio_wav_path) and os.path.getsize(audio_wav_path) > 44
    )
    has_subs = bool(
        embed_subtitles and srt_path and os.path.exists(srt_path) and os.path.getsize(srt_path) > 0
    )

    if has_audio and audio_wav_path is not None:
        cmd.extend(["-i", audio_wav_path])
    if has_subs and srt_path is not None:
        cmd.extend(["-i", srt_path])

    cmd.extend(["-map", "0:v:0"])
    if has_audio:
        cmd.extend(["-map", "1:a:0"])
    if has_subs:
        sub_input_idx = 2 if has_audio else 1
        cmd.extend(["-map", f"{sub_input_idx}:0"])

    # Copy video when container-compatible; VP8 in MP4 must be transcoded.
    if is_mp4:
        cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"])
    else:
        cmd.extend(["-c:v", "copy"])

    if has_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    if has_subs:
        cmd.extend(["-c:s", "mov_text" if is_mp4 else "srt"])
    if is_mp4:
        cmd.extend(["-movflags", "+faststart"])

    cmd.append(output_path)
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            env=host_env(),
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return False, f"ffmpeg mux failed: {err[-400:]}"
        return True, ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"ffmpeg mux error: {exc}"


class LiveTranscriber:
    """Streams live PCM chunks through either Soniox or the active Vocalinux engine."""

    def __init__(
        self,
        speech_engine: Any,
        *,
        use_soniox: bool = False,
        language: str = "auto",
        enable_diarization: bool = True,
        on_update: Optional[Callable[[dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._speech_engine = speech_engine
        self._use_soniox = use_soniox or getattr(speech_engine, "engine", None) == "soniox"
        self._language = language
        self._enable_diarization = enable_diarization
        self._on_update = on_update
        self._on_error = on_error
        self._soniox_session: Optional[SonioxRealtimeSession] = None
        self._chunk_queue: queue.Queue[Optional[list[bytes]]] = queue.Queue(maxsize=16)
        self._worker: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._buf: list[bytes] = []
        self._buf_has_speech = False
        self._silence_s = 0.0
        self._buf_duration_s = 0.0

    def start(self) -> bool:
        """Start the underlying real-time or chunked transcription pipeline."""
        self._stop_event.clear()
        if self._use_soniox:
            session = self._speech_engine.create_soniox_session(
                on_event=self._handle_soniox_event,
                on_error=self._handle_error,
                enable_endpoint_detection=True,
                enable_speaker_diarization=self._enable_diarization,
                language=self._language,
            )
            if not session.start(wait_connected=False):
                return False
            self._soniox_session = session
            return True

        self._worker = threading.Thread(
            target=self._local_worker,
            name="subtitle-local-stt",
            daemon=True,
        )
        self._worker.start()
        return True

    def feed_audio(self, pcm_bytes: bytes) -> None:
        """Feed one 16kHz mono ``s16le`` chunk into the live transcriber."""
        if self._stop_event.is_set() or not pcm_bytes:
            return
        if self._soniox_session is not None:
            self._soniox_session.send_audio(pcm_bytes)
            return

        # Energy-segmented chunking for non-streaming local/remote engines.
        import numpy as np

        samples = np.frombuffer(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)], dtype=np.int16)
        duration_s = samples.size / float(CAPTURE_SAMPLE_RATE) if samples.size else 0.0
        energy = float(np.abs(samples.astype(np.float32)).mean()) if samples.size else 0.0
        is_speech = energy >= 260.0

        self._buf.append(pcm_bytes)
        self._buf_duration_s += duration_s
        if is_speech:
            self._buf_has_speech = True
            self._silence_s = 0.0
        else:
            self._silence_s += duration_s

        should_flush = self._buf_has_speech and (
            self._silence_s >= 0.85 or self._buf_duration_s >= 4.5
        )
        if should_flush:
            self._enqueue_buf()
        elif not self._buf_has_speech and self._buf_duration_s >= 2.0:
            self._buf.clear()
            self._buf_duration_s = 0.0

    def _enqueue_buf(self) -> None:
        if not self._buf:
            return
        segment = self._buf.copy()
        self._buf.clear()
        self._buf_has_speech = False
        self._silence_s = 0.0
        self._buf_duration_s = 0.0
        try:
            self._chunk_queue.put_nowait(segment)
        except queue.Full:
            logger.warning("Subtitle transcription queue full; dropping segment")

    def stop(self) -> None:
        """Flush pending audio and cleanly shut down transcription."""
        self._stop_event.set()
        if self._soniox_session is not None:
            try:
                self._soniox_session.finish(wait_timeout=5.0)
            except Exception as exc:
                logger.debug("Error finishing Soniox subtitle session: %s", exc)
            self._soniox_session = None
            return

        if self._buf and self._buf_has_speech:
            self._enqueue_buf()
        try:
            self._chunk_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker is not None:
            self._worker.join(timeout=6.0)
            self._worker = None

    def _handle_soniox_event(self, event: SonioxTranscriptEvent) -> None:
        if self._on_update is None:
            return
        self._on_update(
            {
                "final_text": event.final_text,
                "non_final_text": event.non_final_text,
                "speaker": event.speaker,
                "start_ms": event.start_ms,
                "end_ms": event.end_ms,
                "utterance_ended": event.utterance_ended,
            }
        )

    def _handle_error(self, message: str) -> None:
        if self._on_error is not None:
            self._on_error(message)

    def _local_worker(self) -> None:
        while True:
            try:
                segment = self._chunk_queue.get(timeout=0.2)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue
            if segment is None:
                break
            try:
                text = self._transcribe_segment(segment)
            except Exception as exc:
                logger.error("Local subtitle transcription failed: %s", exc)
                self._handle_error(str(exc))
                continue
            if text and self._on_update is not None:
                self._on_update(
                    {
                        "final_text": text.strip() + " ",
                        "non_final_text": "",
                        "speaker": None,
                        "start_ms": None,
                        "end_ms": None,
                        "utterance_ended": True,
                    }
                )

    def _transcribe_segment(self, audio_buffer: list[bytes]) -> str:
        engine = self._speech_engine
        name = getattr(engine, "engine", "")
        if name == "whisper_cpp":
            return str(engine._transcribe_with_whispercpp(audio_buffer) or "")
        if name == "whisper":
            return str(engine._transcribe_with_whisper(audio_buffer) or "")
        if name == "faster_whisper":
            return str(engine._transcribe_with_faster_whisper(audio_buffer) or "")
        if name == "parakeet":
            return str(engine._transcribe_with_parakeet(audio_buffer) or "")
        if name == "vosk":
            import json

            with engine._model_lock:
                if engine.recognizer is None:
                    return ""
                for data in audio_buffer:
                    engine.recognizer.AcceptWaveform(data)
                return str(json.loads(engine.recognizer.FinalResult()).get("text", ""))
        if name == "openrouter":
            return str(engine._transcribe_with_openrouter(audio_buffer) or "")
        if name == "remote_api":
            with engine._model_lock:
                session = engine._http_session
            if session is None:
                return ""
            return str(engine._transcribe_with_remote_api(audio_buffer, session) or "")
        return ""


class SubtitleRecordingSession:
    """Orchestrates live subtitles, hot-swappable audio capture, and optional screen recording."""

    def __init__(
        self,
        speech_engine: Any,
        *,
        audio_source: Optional[AudioSource] = None,
        record_screen: bool = True,
        output_dir: str = "",
        container_format: str = "mkv",
        fps: int = 30,
        embed_subtitles: bool = True,
        save_transcript: bool = True,
        use_soniox: bool = False,
        language: str = "auto",
        show_speaker_labels: bool = True,
        on_subtitle: Optional[Callable[[list[SubtitleCue], str, str, Optional[str]], None]] = None,
        on_level: Optional[Callable[[float], None]] = None,
        on_state: Optional[Callable[[str, str], None]] = None,
        on_elapsed: Optional[Callable[[float], None]] = None,
        on_source_changed: Optional[Callable[[AudioSource], None]] = None,
    ) -> None:
        self._speech_engine = speech_engine
        self._audio_source = audio_source or default_audio_source()
        self.record_screen = bool(record_screen)
        self.output_dir = (output_dir or "").strip() or DEFAULT_OUTPUT_DIR
        self.container_format = "mp4" if container_format == "mp4" else "mkv"
        self.fps = max(1, min(60, int(fps)))
        self.embed_subtitles = bool(embed_subtitles)
        self.save_transcript = bool(save_transcript)
        self.use_soniox = bool(use_soniox)
        self.language = language or "auto"
        self.show_speaker_labels = bool(show_speaker_labels)

        self._on_subtitle = on_subtitle
        self._on_level = on_level
        self._on_state = on_state
        self._on_elapsed = on_elapsed
        self._on_source_changed = on_source_changed

        self._state = "idle"
        self._warnings: list[str] = []
        self._writer = TranscriptWriter(include_speakers=self.show_speaker_labels)
        self._recorder: Optional[ScreenRecorderBackend] = None
        self._audio_capture: Optional[AudioSourceCapture] = None
        self._transcriber: Optional[LiveTranscriber] = None
        self._wav_file: Optional[wave.Wave_write] = None
        self._wav_lock = threading.Lock()
        self._wav_samples_written = 0
        self._start_monotonic = 0.0
        self._paused = False
        self._timer_stop = threading.Event()
        self._timer_thread: Optional[threading.Thread] = None

        self._base_path = ""
        self._raw_video_path = ""
        self._raw_audio_path = ""

    @property
    def state(self) -> str:
        """Current session state: idle, preparing, running, paused, stopping, or error."""
        return self._state

    @property
    def current_source(self) -> AudioSource:
        """Active audio source."""
        if self._audio_capture is not None:
            return self._audio_capture.current_source
        return self._audio_source

    def elapsed_ms(self) -> int:
        """Milliseconds elapsed since session capture began."""
        if self._start_monotonic <= 0.0:
            return 0
        return max(0, int((time.monotonic() - self._start_monotonic) * 1000))

    def _set_state(self, state: str, message: str = "") -> None:
        self._state = state
        if self._on_state is not None:
            try:
                self._on_state(state, message)
            except Exception:
                logger.debug("on_state callback raised", exc_info=True)

    def _emit_subtitle_state(self) -> None:
        if self._on_subtitle is None:
            return
        cues, active_final, active_interim, active_speaker = self._writer.get_display_snapshot()
        try:
            self._on_subtitle(cues, active_final, active_interim, active_speaker)
        except Exception:
            logger.debug("on_subtitle callback raised", exc_info=True)

    def _handle_transcriber_update(self, update: dict[str, Any]) -> None:
        self._writer.update(
            final_text=str(update.get("final_text") or ""),
            non_final_text=str(update.get("non_final_text") or ""),
            speaker=update.get("speaker"),
            start_ms=update.get("start_ms"),
            end_ms=update.get("end_ms"),
            utterance_ended=bool(update.get("utterance_ended", False)),
            elapsed_ms=self.elapsed_ms(),
        )
        self._emit_subtitle_state()

    def _handle_warning(self, message: str) -> None:
        logger.warning("Subtitle session warning: %s", message)
        self._warnings.append(message)
        if self._on_state is not None:
            self._on_state(self._state, message)

    def _handle_audio_chunk(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        # Write wall-clock-synced PCM to the WAV track when recording screen.
        if self._wav_file is not None:
            with self._wav_lock:
                if self._wav_file is not None:
                    expected_samples = int(
                        (time.monotonic() - self._start_monotonic) * CAPTURE_SAMPLE_RATE
                    )
                    gap = expected_samples - self._wav_samples_written
                    chunk_samples = len(pcm_bytes) // CAPTURE_SAMPLE_WIDTH
                    # Pad brief switch gaps (>200ms) with silence so A/V stays locked.
                    if gap > int(CAPTURE_SAMPLE_RATE * 0.25) + chunk_samples:
                        pad_samples = min(gap - chunk_samples, CAPTURE_SAMPLE_RATE * 5)
                        if pad_samples > 0:
                            self._wav_file.writeframes(
                                b"\x00" * (pad_samples * CAPTURE_SAMPLE_WIDTH)
                            )
                            self._wav_samples_written += pad_samples
                    self._wav_file.writeframes(pcm_bytes)
                    self._wav_samples_written += chunk_samples

        if self._transcriber is not None:
            self._transcriber.feed_audio(pcm_bytes)

    def _timer_loop(self) -> None:
        while not self._timer_stop.wait(timeout=0.5):
            if self._on_elapsed is not None:
                try:
                    self._on_elapsed(self.elapsed_ms() / 1000.0)
                except Exception:
                    pass

    def start(self) -> tuple[bool, str]:
        """Start screen recording (if enabled), audio capture, and live transcription."""
        if self._state in ("preparing", "running", "paused"):
            return False, "Session already running."

        self._warnings = []
        self._writer.reset()
        self._set_state("preparing", "Starting session…")

        needs_disk = self.record_screen or self.save_transcript
        if needs_disk:
            os.makedirs(self.output_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._base_path = os.path.join(self.output_dir, f"vocalinux_{stamp}")
        else:
            self._base_path = ""
        self._raw_video_path = ""
        self._raw_audio_path = ""

        # Start screen recorder FIRST so the portal dialog completes before
        # timestamps/subtitles start ticking at 00:00:00.
        if self.record_screen:
            backend_id, desc = detect_screen_recorder_backend()
            if not backend_id:
                self._set_state("error", desc)
                return False, desc
            self._set_state("preparing", f"Select screen to record ({desc})…")
            self._raw_video_path = f"{self._base_path}.video_only.mkv"
            recorder = _create_screen_recorder(backend_id)
            ok, err = recorder.start(self._raw_video_path, fps=self.fps)
            if not ok:
                self._set_state("idle", err or "Screen recording cancelled.")
                return False, err or "Screen recording cancelled."
            self._recorder = recorder

            self._raw_audio_path = f"{self._base_path}.audio.wav"
            wav = wave.open(self._raw_audio_path, "wb")
            wav.setnchannels(CAPTURE_CHANNELS)
            wav.setsampwidth(CAPTURE_SAMPLE_WIDTH)
            wav.setframerate(CAPTURE_SAMPLE_RATE)
            self._wav_file = wav
            self._wav_samples_written = 0

        self._start_monotonic = time.monotonic()
        self._paused = False

        # Start live transcriber (Soniox streaming or local chunked engine).
        transcriber = LiveTranscriber(
            self._speech_engine,
            use_soniox=self.use_soniox,
            language=self.language,
            enable_diarization=self.show_speaker_labels,
            on_update=self._handle_transcriber_update,
            on_error=self._handle_warning,
        )
        if not transcriber.start():
            msg = "Could not start live transcriber (check API key or speech model)."
            self._cleanup_on_start_failure()
            self._set_state("error", msg)
            return False, msg
        self._transcriber = transcriber

        # Start hot-swappable audio capture.
        capture = AudioSourceCapture(
            source=self._audio_source,
            on_chunk=self._handle_audio_chunk,
            on_level=self._on_level,
            on_source_changed=self._on_source_changed,
            on_error=self._handle_warning,
        )
        capture.start()
        self._audio_capture = capture

        self._timer_stop.clear()
        self._timer_thread = threading.Thread(target=self._timer_loop, daemon=True)
        self._timer_thread.start()

        self._set_state("running", f"Listening on {self._audio_source.label}")
        return True, ""

    def _cleanup_on_start_failure(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None
        if self._wav_file is not None:
            with self._wav_lock:
                self._wav_file.close()
                self._wav_file = None

    def pause(self) -> None:
        """Pause audio forwarding and subtitle updates."""
        if self._state != "running":
            return
        self._paused = True
        if self._audio_capture is not None:
            self._audio_capture.pause()
        self._set_state("paused", "Paused")

    def resume(self) -> None:
        """Resume audio forwarding and subtitle updates."""
        if self._state != "paused":
            return
        self._paused = False
        if self._audio_capture is not None:
            self._audio_capture.resume()
        self._set_state("running", f"Listening on {self.current_source.label}")

    def switch_audio_source(self, source: AudioSource) -> None:
        """Hot-switch the active audio source mid-recording or mid-subtitle session."""
        self._audio_source = source
        if self._audio_capture is not None:
            self._audio_capture.switch_source(source)
        if self._state == "running":
            self._set_state("running", f"Audio source: {source.label}")

    def stop(self) -> SessionResult:
        """Stop capture, flush final subtitles, save transcripts, and mux video/audio."""
        if self._state == "idle":
            return SessionResult()

        needs_disk = self.record_screen or self.save_transcript
        self._set_state(
            "stopping",
            "Finalizing recording & subtitles…" if needs_disk else "Stopping live subtitles…",
        )
        duration_s = self.elapsed_ms() / 1000.0
        self._timer_stop.set()
        if self._timer_thread is not None:
            self._timer_thread.join(timeout=1.0)
            self._timer_thread = None

        if self._audio_capture is not None:
            self._audio_capture.stop()
            self._audio_capture = None

        if self._recorder is not None:
            self._recorder.stop()
            self._recorder = None

        if self._transcriber is not None:
            self._transcriber.stop()
            self._transcriber = None

        self._writer.flush(elapsed_ms=int(duration_s * 1000))
        self._emit_subtitle_state()

        if self._wav_file is not None:
            with self._wav_lock:
                self._wav_file.close()
                self._wav_file = None

        srt_path: Optional[str] = None
        vtt_path: Optional[str] = None
        txt_path: Optional[str] = None
        if self._base_path and (
            self.save_transcript or (self.record_screen and self.embed_subtitles)
        ):
            srt_path, vtt_path, txt_path = self._writer.save(self._base_path)

        final_video_path: Optional[str] = None
        final_audio_path: Optional[str] = self._raw_audio_path or None

        if self.record_screen and self._raw_video_path and os.path.exists(self._raw_video_path):
            out_path = f"{self._base_path}.{self.container_format}"
            ok, err = mux_recording(
                self._raw_video_path,
                self._raw_audio_path or None,
                srt_path,
                out_path,
                embed_subtitles=self.embed_subtitles,
            )
            if ok:
                final_video_path = out_path
                try:
                    os.remove(self._raw_video_path)
                except OSError:
                    pass
                if self._raw_audio_path:
                    try:
                        os.remove(self._raw_audio_path)
                        final_audio_path = None
                    except OSError:
                        pass
            else:
                self._warnings.append(err)
                final_video_path = self._raw_video_path

        # If transcript files were only created temporarily for embedding, remove them.
        if not self.save_transcript:
            for temp_path in (srt_path, vtt_path, txt_path):
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
            srt_path = vtt_path = txt_path = None

        result = SessionResult(
            video_path=final_video_path,
            audio_path=final_audio_path,
            srt_path=srt_path,
            vtt_path=vtt_path,
            txt_path=txt_path,
            duration_s=duration_s,
            cue_count=len(self._writer.get_cues()),
            warnings=list(self._warnings),
        )
        self._set_state("idle", "Saved" if result.video_path or result.srt_path else "Stopped")
        return result
