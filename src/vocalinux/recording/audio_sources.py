"""Audio source discovery and hot-swappable PCM capture for live subtitles.

Supports microphones, PulseAudio/PipeWire desktop/system audio monitors
(``.monitor`` sources), and a real-time mixed "Microphone + System Audio" mode.
The active source can be changed mid-session via
:meth:`AudioSourceCapture.switch_source` without interrupting transcription or
screen recording.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from ..utils.host_process import host_env

logger = logging.getLogger(__name__)

CAPTURE_SAMPLE_RATE = 16000
CAPTURE_CHANNELS = 1
CAPTURE_SAMPLE_WIDTH = 2  # int16 (s16le)
CAPTURE_CHUNK_SAMPLES = 1024  # 64 ms at 16 kHz — low latency for live STT
CAPTURE_CHUNK_BYTES = CAPTURE_CHUNK_SAMPLES * CAPTURE_CHANNELS * CAPTURE_SAMPLE_WIDTH


@dataclass(frozen=True)
class AudioSource:
    """Selectable audio capture source for dictation or live subtitles."""

    id: str
    label: str
    kind: str  # "default", "microphone", "monitor", "mix"
    backend: str  # "pulse", "pipewire", "pyaudio", "mix", "auto"
    device_ref: str = ""
    is_default: bool = False
    mic_ref: str = ""
    monitor_ref: str = ""
    mic_backend: str = ""
    monitor_backend: str = ""


def default_audio_source() -> AudioSource:
    """Return the fallback system-default microphone source descriptor."""
    return AudioSource(
        id="default",
        label="[Default] System Default Microphone",
        kind="default",
        backend="auto",
        device_ref="",
        is_default=True,
    )


def build_mix_source(mic: AudioSource, monitor: AudioSource) -> AudioSource:
    """Create a mixed source combining a microphone and a system audio monitor."""
    mic_name = mic.label.replace("[Mic] ", "").replace("[Default] ", "")
    mon_name = monitor.label.replace("[System] ", "")
    return AudioSource(
        id=f"mix:{mic.id}|{monitor.id}",
        label=f"[Both] {mic_name} + {mon_name}",
        kind="mix",
        backend="mix",
        device_ref="",
        mic_ref=mic.device_ref,
        monitor_ref=monitor.device_ref,
        mic_backend=mic.backend,
        monitor_backend=monitor.backend,
    )


def compute_audio_level(pcm_bytes: bytes) -> float:
    """Return normalized 0-100 audio amplitude level for ``s16le`` PCM bytes."""
    if not pcm_bytes:
        return 0.0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return 0.0
    import numpy as np

    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16)
    if samples.size == 0:
        return 0.0
    mean_abs = float(np.abs(samples.astype(np.float32)).mean())
    return min(100.0, mean_abs / 327.68)


def mix_pcm_int16(first: bytes, second: bytes) -> bytes:
    """Mix two mono ``s16le`` PCM buffers with int32 headroom and clipping protection."""
    if not first:
        return second
    if not second:
        return first
    import numpy as np

    a = np.frombuffer(first[: len(first) - (len(first) % 2)], dtype=np.int16)
    b = np.frombuffer(second[: len(second) - (len(second) % 2)], dtype=np.int16)
    if a.size == 0:
        return bytes(b.tobytes())
    if b.size == 0:
        return bytes(a.tobytes())
    length = max(a.size, b.size)
    if a.size < length:
        a = np.pad(a, (0, length - a.size))
    if b.size < length:
        b = np.pad(b, (0, length - b.size))
    mixed = np.clip(a.astype(np.int32) + b.astype(np.int32), -32768, 32767).astype(np.int16)
    return bytes(mixed.tobytes())


def parse_pactl_info(output: str) -> tuple[str, str]:
    """Extract ``(default_source, default_sink)`` from ``pactl info`` output."""
    default_source = ""
    default_sink = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Default Source:"):
            default_source = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Default Sink:"):
            default_sink = stripped.split(":", 1)[1].strip()
    return default_source, default_sink


def parse_pactl_sources(
    output: str,
    default_source: str = "",
    default_sink: str = "",
) -> list[AudioSource]:
    """Parse ``pactl list sources`` output into microphone and monitor descriptors."""
    sources: list[AudioSource] = []
    current: dict[str, str] = {}

    def _flush() -> None:
        name = current.get("name", "").strip()
        if not name:
            return
        desc = current.get("description", "").strip() or name
        monitor_of = current.get("monitor_of", "").strip()
        is_monitor = name.endswith(".monitor") or (bool(monitor_of) and monitor_of.lower() != "n/a")
        kind = "monitor" if is_monitor else "microphone"
        prefix = "[System] " if is_monitor else "[Mic] "
        is_default = (is_monitor and bool(default_sink) and name == f"{default_sink}.monitor") or (
            not is_monitor and bool(default_source) and name == default_source
        )
        suffix = " (default)" if is_default else ""
        sources.append(
            AudioSource(
                id=f"pa:{name}",
                label=f"{prefix}{desc}{suffix}",
                kind=kind,
                backend="pulse",
                device_ref=name,
                is_default=is_default,
            )
        )

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Source #"):
            _flush()
            current = {}
            continue
        if line.startswith("Name:"):
            current["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("Description:"):
            current["description"] = line.split(":", 1)[1].strip()
        elif line.startswith("Monitor of Sink:"):
            current["monitor_of"] = line.split(":", 1)[1].strip()
    _flush()
    return sources


def parse_pw_dump_sources(raw_json: str) -> list[AudioSource]:
    """Parse ``pw-dump`` JSON output into PipeWire mic and sink-monitor sources."""
    try:
        objects = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(objects, list):
        return []

    sources: list[AudioSource] = []
    seen_names: set[str] = set()
    for obj in objects:
        if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info")
        if not isinstance(info, dict):
            continue
        props = info.get("props")
        if not isinstance(props, dict):
            continue
        media_class = str(props.get("media.class", ""))
        node_name = str(props.get("node.name", "")).strip()
        if not node_name or node_name in seen_names:
            continue
        desc = (
            str(props.get("node.description", "")).strip()
            or str(props.get("node.nick", "")).strip()
            or node_name
        )
        if media_class == "Audio/Source":
            seen_names.add(node_name)
            sources.append(
                AudioSource(
                    id=f"pw:{node_name}",
                    label=f"[Mic] {desc}",
                    kind="microphone",
                    backend="pipewire",
                    device_ref=node_name,
                )
            )
        elif media_class == "Audio/Sink":
            seen_names.add(node_name)
            sources.append(
                AudioSource(
                    id=f"pw-mon:{node_name}",
                    label=f"[System] Monitor of {desc}",
                    kind="monitor",
                    backend="pipewire",
                    device_ref=node_name,
                )
            )
    return sources


def _list_pyaudio_sources() -> list[AudioSource]:
    """Enumerate input devices via PyAudio as a portable fallback."""
    try:
        import pyaudio
    except ImportError:
        return []

    sources: list[AudioSource] = []
    pa = None
    try:
        pa = pyaudio.PyAudio()
        try:
            default_idx = pa.get_default_input_device_info().get("index")
        except (IOError, OSError):
            default_idx = None
        for idx in range(pa.get_device_count()):
            try:
                info = pa.get_device_info_by_index(idx)
            except (IOError, OSError):
                continue
            if int(info.get("maxInputChannels", 0) or 0) <= 0:
                continue
            name = str(info.get("name", "")).strip() or f"Device {idx}"
            low = name.lower()
            if any(skip in low for skip in ("sysdefault", "dmix", "dsnoop", "spdif", "iec958")):
                continue
            is_monitor = "monitor" in low
            kind = "monitor" if is_monitor else "microphone"
            prefix = "[System] " if is_monitor else "[Mic] "
            is_default = idx == default_idx
            suffix = " (default)" if is_default else ""
            sources.append(
                AudioSource(
                    id=f"pyaudio:{idx}:{name}",
                    label=f"{prefix}{name}{suffix}",
                    kind=kind,
                    backend="pyaudio",
                    device_ref=str(idx),
                    is_default=is_default,
                )
            )
    except Exception as exc:
        logger.debug("PyAudio source enumeration failed: %s", exc)
    finally:
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass
    return sources


def _run_text_cmd(cmd: list[str], timeout: float = 3.0) -> Optional[str]:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=host_env(),
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        logger.debug("Command %s failed: %s", cmd[0], exc)
    return None


def list_audio_sources() -> list[AudioSource]:
    """Discover selectable microphones, system-audio monitors, and a mixed option."""
    discovered: list[AudioSource] = []

    if shutil.which("pactl"):
        info_out = _run_text_cmd(["pactl", "info"])
        default_source, default_sink = parse_pactl_info(info_out or "")
        sources_out = _run_text_cmd(["pactl", "list", "sources"])
        if sources_out:
            discovered = parse_pactl_sources(sources_out, default_source, default_sink)

    if not discovered and shutil.which("pw-dump"):
        dump_out = _run_text_cmd(["pw-dump"], timeout=4.0)
        if dump_out:
            discovered = parse_pw_dump_sources(dump_out)

    if not discovered:
        discovered = _list_pyaudio_sources()

    mics = [s for s in discovered if s.kind == "microphone"]
    monitors = [s for s in discovered if s.kind == "monitor"]

    result: list[AudioSource] = [default_audio_source()]

    # Offer a one-click "Both: Mic + System Audio" source when both exist.
    if monitors:
        best_mon = next((m for m in monitors if m.is_default), monitors[0])
        best_mic = next((m for m in mics if m.is_default), None)
        if best_mic is None:
            best_mic = mics[0] if mics else default_audio_source()
        result.append(build_mix_source(best_mic, best_mon))

    result.extend(mics)
    result.extend(monitors)
    return result


class _SubprocessPcmReader:
    """Reads raw 16kHz mono ``s16le`` PCM chunks from ``parec`` or ``pw-record``."""

    def __init__(self, cmd: list[str], name: str) -> None:
        self._cmd = cmd
        self._name = name
        self._proc: Optional[subprocess.Popen[bytes]] = None

    def start(self) -> None:
        self._proc = subprocess.Popen(
            self._cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=host_env(),
        )

    def read_chunk(self, size: int = CAPTURE_CHUNK_BYTES) -> bytes:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return b""
        data = bytearray()
        while len(data) < size:
            part = proc.stdout.read(size - len(data))
            if not part:
                break
            data.extend(part)
        return bytes(data)

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except OSError:
                pass
        except OSError:
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass


class _PyAudioPcmReader:
    """Reads mono 16kHz ``s16le`` PCM chunks from a PyAudio input stream."""

    def __init__(self, device_index: Optional[int] = None) -> None:
        self._device_index = device_index
        self._pa = None
        self._stream = None
        self._rate = CAPTURE_SAMPLE_RATE
        self._channels = 1

    def start(self) -> None:
        import pyaudio

        pa = pyaudio.PyAudio()
        self._pa = pa
        rates_to_try = [CAPTURE_SAMPLE_RATE, 48000, 44100, 32000]
        channels_to_try = [1, 2]
        last_err: Optional[Exception] = None
        for ch in channels_to_try:
            for rate in rates_to_try:
                kwargs: dict[str, object] = {
                    "format": pyaudio.paInt16,
                    "channels": ch,
                    "rate": rate,
                    "input": True,
                    "frames_per_buffer": CAPTURE_CHUNK_SAMPLES,
                }
                if self._device_index is not None:
                    kwargs["input_device_index"] = self._device_index
                try:
                    self._stream = pa.open(**kwargs)
                    self._rate = rate
                    self._channels = ch
                    return
                except (IOError, OSError) as exc:
                    last_err = exc
        raise RuntimeError(f"Could not open PyAudio input stream: {last_err}")

    def read_chunk(self, size: int = CAPTURE_CHUNK_BYTES) -> bytes:
        stream = self._stream
        if stream is None:
            return b""
        samples_needed = int(CAPTURE_CHUNK_SAMPLES * (self._rate / CAPTURE_SAMPLE_RATE))
        raw = stream.read(samples_needed, exception_on_overflow=False)
        if self._channels == 1 and self._rate == CAPTURE_SAMPLE_RATE:
            return raw
        import numpy as np

        arr = np.frombuffer(raw, dtype=np.int16)
        if self._channels > 1:
            usable = arr.size - (arr.size % self._channels)
            arr = arr[:usable].reshape(-1, self._channels).mean(axis=1).astype(np.int16)
        if self._rate != CAPTURE_SAMPLE_RATE and arr.size > 0:
            target_len = max(1, int(round(arr.size * CAPTURE_SAMPLE_RATE / self._rate)))
            arr = np.interp(
                np.linspace(0, arr.size - 1, target_len),
                np.arange(arr.size),
                arr.astype(np.float32),
            ).astype(np.int16)
        return arr.tobytes()

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None


def _build_reader(backend: str, device_ref: str, is_monitor: bool = False):
    """Instantiate the best PCM reader for ``(backend, device_ref)``."""
    if backend in ("pulse", "auto") and shutil.which("parec"):
        cmd = [
            "parec",
            "--raw",
            "--format=s16le",
            f"--rate={CAPTURE_SAMPLE_RATE}",
            f"--channels={CAPTURE_CHANNELS}",
            "--latency-msec=40",
        ]
        if device_ref:
            cmd.append(f"--device={device_ref}")
        return _SubprocessPcmReader(cmd, f"parec:{device_ref or 'default'}")

    if backend in ("pipewire", "auto") and shutil.which("pw-record"):
        cmd = [
            "pw-record",
            "--raw",
            "--format=s16",
            f"--rate={CAPTURE_SAMPLE_RATE}",
            f"--channels={CAPTURE_CHANNELS}",
        ]
        if is_monitor and device_ref:
            cmd.extend(["-P", "{ stream.capture.sink=true }", f"--target={device_ref}"])
        elif device_ref:
            cmd.append(f"--target={device_ref}")
        cmd.append("-")
        return _SubprocessPcmReader(cmd, f"pw-record:{device_ref or 'default'}")

    idx: Optional[int] = None
    if backend == "pyaudio" and device_ref.isdigit():
        idx = int(device_ref)
    return _PyAudioPcmReader(device_index=idx)


class AudioSourceCapture:
    """Continuous 16kHz mono PCM capture supporting live audio-source switching."""

    def __init__(
        self,
        source: Optional[AudioSource] = None,
        on_chunk: Optional[Callable[[bytes], None]] = None,
        on_level: Optional[Callable[[float], None]] = None,
        on_source_changed: Optional[Callable[[AudioSource], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._source: AudioSource = source or default_audio_source()
        self._on_chunk = on_chunk
        self._on_level = on_level
        self._on_source_changed = on_source_changed
        self._on_error = on_error
        self._running = False
        self._paused = False
        self._switch_lock = threading.Lock()
        self._stop_worker_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._active_readers: list[object] = []

    @property
    def current_source(self) -> AudioSource:
        """Return the currently selected :class:`AudioSource`."""
        return self._source

    @property
    def is_running(self) -> bool:
        """Return True while audio capture is active."""
        return self._running

    @property
    def is_paused(self) -> bool:
        """Return True while chunk emission is paused."""
        return self._paused

    def start(self) -> None:
        """Start capturing from the configured source."""
        with self._switch_lock:
            if self._running:
                return
            self._running = True
            self._paused = False
            self._start_worker_locked(self._source)

    def pause(self) -> None:
        """Pause emitting captured chunks without closing the session."""
        self._paused = True

    def resume(self) -> None:
        """Resume emitting captured chunks."""
        self._paused = False

    def switch_source(self, new_source: AudioSource) -> None:
        """Hot-switch audio capture to ``new_source`` while running (or update before start)."""
        with self._switch_lock:
            logger.info("Switching live audio source: %s -> %s", self._source.id, new_source.id)
            self._source = new_source
            if self._running:
                self._stop_worker_locked()
                self._start_worker_locked(new_source)
        if self._on_source_changed is not None:
            try:
                self._on_source_changed(new_source)
            except Exception:
                logger.debug("on_source_changed callback raised", exc_info=True)

    def stop(self) -> None:
        """Stop audio capture and terminate any active reader subprocesses/streams."""
        with self._switch_lock:
            self._running = False
            self._paused = False
            self._stop_worker_locked()

    def _start_worker_locked(self, source: AudioSource) -> None:
        self._stop_worker_event = threading.Event()
        stop_ev = self._stop_worker_event
        thread = threading.Thread(
            target=self._capture_loop,
            args=(source, stop_ev),
            name=f"audio-capture-{source.kind}",
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _stop_worker_locked(self) -> None:
        self._stop_worker_event.set()
        readers = list(self._active_readers)
        self._active_readers.clear()
        for reader in readers:
            try:
                reader.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
        thread = self._worker_thread
        self._worker_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)

    def _emit_chunk(self, chunk: bytes) -> None:
        if not chunk or self._paused:
            return
        if self._on_level is not None:
            try:
                self._on_level(compute_audio_level(chunk))
            except Exception:
                pass
        if self._on_chunk is not None:
            try:
                self._on_chunk(chunk)
            except Exception:
                logger.debug("on_chunk callback raised", exc_info=True)

    def _report_error(self, message: str) -> None:
        logger.error("Audio capture error: %s", message)
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:
                pass

    def _capture_loop(self, source: AudioSource, stop_ev: threading.Event) -> None:
        if source.kind == "mix":
            self._capture_mixed(source, stop_ev)
            return

        is_monitor = source.kind == "monitor"
        try:
            reader = _build_reader(source.backend, source.device_ref, is_monitor=is_monitor)
            reader.start()
        except Exception as exc:
            self._report_error(f"Could not open audio source '{source.label}': {exc}")
            return

        with self._switch_lock:
            if stop_ev.is_set():
                reader.stop()
                return
            self._active_readers.append(reader)

        try:
            while not stop_ev.is_set():
                chunk = reader.read_chunk(CAPTURE_CHUNK_BYTES)
                if not chunk:
                    if not stop_ev.is_set():
                        time.sleep(0.02)
                        # Check if stream permanently ended
                        proc = getattr(reader, "_proc", None)
                        if proc is not None and proc.poll() is not None:
                            self._report_error(
                                f"Audio source '{source.label}' stopped unexpectedly."
                            )
                            break
                    continue
                self._emit_chunk(chunk)
        except Exception as exc:
            if not stop_ev.is_set():
                self._report_error(f"Audio capture failed on '{source.label}': {exc}")
        finally:
            try:
                reader.stop()
            except Exception:
                pass

    def _capture_mixed(self, source: AudioSource, stop_ev: threading.Event) -> None:
        """Capture mic + system monitor in parallel and emit mixed PCM chunks."""
        mic_reader = None
        mon_reader = None
        try:
            mic_reader = _build_reader(
                source.mic_backend or "auto", source.mic_ref, is_monitor=False
            )
            mon_reader = _build_reader(
                source.monitor_backend or "auto", source.monitor_ref, is_monitor=True
            )
            mic_reader.start()
            mon_reader.start()
        except Exception as exc:
            for r in (mic_reader, mon_reader):
                if r is not None:
                    try:
                        r.stop()
                    except Exception:
                        pass
            self._report_error(f"Could not open mixed audio source '{source.label}': {exc}")
            return

        with self._switch_lock:
            if stop_ev.is_set():
                mic_reader.stop()
                mon_reader.stop()
                return
            self._active_readers.extend([mic_reader, mon_reader])

        mic_buf = bytearray()
        mon_buf = bytearray()
        buf_lock = threading.Lock()

        def _pump(reader: object, target: bytearray) -> None:
            while not stop_ev.is_set():
                try:
                    data = reader.read_chunk(CAPTURE_CHUNK_BYTES)  # type: ignore[attr-defined]
                except Exception:
                    break
                if not data:
                    time.sleep(0.01)
                    proc = getattr(reader, "_proc", None)
                    if proc is not None and proc.poll() is not None:
                        break
                    continue
                with buf_lock:
                    target.extend(data)
                    # Cap backlog so one stalled stream never introduces huge latency.
                    max_buf = CAPTURE_CHUNK_BYTES * 8
                    if len(target) > max_buf:
                        del target[: len(target) - max_buf]

        t_mic = threading.Thread(target=_pump, args=(mic_reader, mic_buf), daemon=True)
        t_mon = threading.Thread(target=_pump, args=(mon_reader, mon_buf), daemon=True)
        t_mic.start()
        t_mon.start()

        chunk_interval_s = CAPTURE_CHUNK_SAMPLES / float(CAPTURE_SAMPLE_RATE)
        next_tick = time.monotonic()
        try:
            while not stop_ev.is_set():
                next_tick += chunk_interval_s
                sleep_s = next_tick - time.monotonic()
                if sleep_s > 0:
                    stop_ev.wait(timeout=sleep_s)
                if stop_ev.is_set():
                    break
                with buf_lock:
                    mic_part = bytes(mic_buf[:CAPTURE_CHUNK_BYTES])
                    del mic_buf[:CAPTURE_CHUNK_BYTES]
                    mon_part = bytes(mon_buf[:CAPTURE_CHUNK_BYTES])
                    del mon_buf[:CAPTURE_CHUNK_BYTES]
                if not mic_part and not mon_part:
                    continue
                self._emit_chunk(mix_pcm_int16(mic_part, mon_part))
        finally:
            stop_ev.set()
            mic_reader.stop()
            mon_reader.stop()
            t_mic.join(timeout=0.5)
            t_mon.join(timeout=0.5)
