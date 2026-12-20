"""Floating real-time subtitle overlay and Live Subtitle / Screen Recording Studio UI.

Provides:
- :class:`SubtitleOverlay` — always-on-top, translucent, draggable subtitle bar
  with inline live audio-source switching, pause/resume, and stop controls.
- :class:`SubtitleStudioWindow` — compact launcher and control panel for
  configuring screen recording, transcription engine (including Soniox real-time),
  audio sources (microphone, system audio monitor, or mixed), subtitle styling,
  and live timestamped transcript review/export.
"""

from __future__ import annotations

import html
import logging
import os
import subprocess
import threading
from datetime import datetime
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from ..recording.audio_sources import AudioSource, default_audio_source, list_audio_sources
from ..recording.subtitle_session import (
    DEFAULT_OUTPUT_DIR,
    SessionResult,
    SubtitleCue,
    SubtitleRecordingSession,
    build_export_cues,
    detect_screen_recorder_backend,
    filter_cues,
    format_timestamp_txt,
    save_transcript_to_path,
)
from ..speech_recognition.engines.soniox_engine import resolve_soniox_api_key
from ..utils.host_process import host_env
from ..utils.vosk_model_info import SUPPORTED_LANGUAGES

logger = logging.getLogger(__name__)


def _format_elapsed(seconds: float) -> str:
    """Format elapsed seconds as ``MM:SS`` or ``HH:MM:SS``."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def build_subtitle_markup(
    cues: list[SubtitleCue],
    active_final: str,
    active_interim: str,
    active_speaker: Optional[str],
    *,
    show_speaker_labels: bool = True,
    max_chars: int = 220,
) -> str:
    """Build safe Pango markup for the floating subtitle overlay."""
    parts: list[str] = []

    def _fmt_speaker(speaker: Optional[str]) -> str:
        if not show_speaker_labels or not speaker:
            return ""
        tag = speaker if speaker.lower().startswith("speaker") else f"S{speaker}"
        return f"<span foreground='#7cc4ff' weight='bold'>[{html.escape(tag)}]</span> "

    current_line = ""
    if active_final:
        current_line += html.escape(active_final)
    if active_interim:
        sep = " " if active_final else ""
        current_line += (
            f"{sep}<span foreground='#cbd5e1' style='italic'>{html.escape(active_interim)}</span>"
        )

    if current_line:
        parts.append(f"{_fmt_speaker(active_speaker)}{current_line}")
    elif cues:
        last = cues[-1]
        parts.append(f"{_fmt_speaker(last.speaker)}{html.escape(last.text.strip())}")

    # Show the previous finalized cue gently above when the active line is short.
    if (
        cues
        and current_line
        and len((active_final + " " + active_interim).strip()) < max_chars // 2
    ):
        prev = cues[-1]
        prev_text = prev.text.strip()
        if len(prev_text) > max_chars // 2:
            prev_text = "…" + prev_text[-(max_chars // 2) :].lstrip()
        prev_line = (
            f"<span foreground='#d1d5db' size='smaller'>"
            f"{_fmt_speaker(prev.speaker)}{html.escape(prev_text)}</span>"
        )
        parts.insert(0, prev_line)

    if not parts:
        return "<span foreground='#9ca3af' style='italic'>Waiting for speech…</span>"
    return "\n".join(parts)


TRANSCRIPT_WINDOWS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("60", "Last 1 min"),
    ("300", "Last 5 min"),
    ("900", "Last 15 min"),
    ("1800", "Last 30 min"),
)

TRANSCRIPT_PANEL_CSS = """
textview.transcript-textview {
    background-color: rgba(23, 28, 36, 0.96);
    color: #f2f5fa;
    caret-color: #93c5fd;
}
textview.transcript-textview text {
    background-color: rgba(23, 28, 36, 0.96);
    color: #f2f5fa;
    caret-color: #93c5fd;
}
textview.transcript-textview text selection {
    background-color: #35629a;
    color: #f8fafc;
}
textview.transcript-textview text selection:focus,
textview.transcript-textview:focus text selection {
    background-color: #2563eb;
    color: #ffffff;
}
textview.transcript-textview text selection:backdrop,
textview.transcript-textview:backdrop text selection,
textview.transcript-textview:backdrop text selection:focus {
    background-color: #35629a;
    color: #f8fafc;
}
scrolledwindow.transcript-scroll {
    border: 1px solid rgba(148, 163, 184, 0.35);
    border-radius: 6px;
}
"""

_TRANSCRIPT_CSS_PROVIDER: Optional[Gtk.CssProvider] = None
_TRANSCRIPT_CSS_SCREENS: set[str] = set()


def _install_transcript_css(widget: Gtk.Widget) -> None:
    """Install high-contrast dark-mode selection CSS for TranscriptPanel once per screen."""
    global _TRANSCRIPT_CSS_PROVIDER
    screen = widget.get_screen() or Gdk.Screen.get_default()
    if screen is None:
        return
    display = screen.get_display()
    screen_key = display.get_name() if display is not None else "default"
    if screen_key in _TRANSCRIPT_CSS_SCREENS:
        return
    if _TRANSCRIPT_CSS_PROVIDER is None:
        provider = Gtk.CssProvider()
        provider.load_from_data(TRANSCRIPT_PANEL_CSS.encode("utf-8"))
        _TRANSCRIPT_CSS_PROVIDER = provider
    Gtk.StyleContext.add_provider_for_screen(
        screen,
        _TRANSCRIPT_CSS_PROVIDER,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    _TRANSCRIPT_CSS_SCREENS.add(screen_key)


def _format_selection_status(char_count: int) -> str:
    """Format a compact footer indicator for the current text selection."""
    if char_count <= 0:
        return ""
    noun = "char" if char_count == 1 else "chars"
    return f"{char_count} {noun} selected"


def _default_transcript_dir() -> str:
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    return docs if os.path.isdir(docs) else os.path.expanduser("~")


def _prompt_save_transcript(
    parent: Optional[Gtk.Window],
    cues: list[SubtitleCue],
    *,
    include_speakers: bool = True,
) -> Optional[str]:
    """Open a Save dialog and write the entire transcript (``.txt``, ``.srt``, or ``.vtt``)."""
    dialog = Gtk.FileChooserDialog(
        title="Save Transcript",
        parent=parent,
        action=Gtk.FileChooserAction.SAVE,
    )
    dialog.add_button("_Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button("_Save", Gtk.ResponseType.ACCEPT)
    dialog.set_do_overwrite_confirmation(True)
    dialog.set_current_folder(_default_transcript_dir())
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dialog.set_current_name(f"vocalinux_transcript_{stamp}.txt")

    for title, pattern in (
        ("Plain text (*.txt)", "*.txt"),
        ("SubRip subtitles (*.srt)", "*.srt"),
        ("WebVTT subtitles (*.vtt)", "*.vtt"),
    ):
        flt = Gtk.FileFilter()
        flt.set_name(title)
        flt.add_pattern(pattern)
        dialog.add_filter(flt)

    chosen_path: Optional[str] = None
    try:
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            path = dialog.get_filename()
            if path:
                root, ext = os.path.splitext(path)
                if ext.lower() not in (".txt", ".srt", ".vtt"):
                    active_filter = dialog.get_filter()
                    fname = active_filter.get_name() if active_filter else ""
                    if "srt" in fname.lower():
                        path = f"{path}.srt"
                    elif "vtt" in fname.lower():
                        path = f"{path}.vtt"
                    else:
                        path = f"{path}.txt"
                chosen_path = save_transcript_to_path(path, cues, include_speakers=include_speakers)
    finally:
        dialog.destroy()
    return chosen_path


class TranscriptPanel(Gtk.Box):
    """Reusable live transcript history panel that can be docked or detached."""

    def __init__(
        self,
        *,
        on_toggle_detach: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_border_width(8)
        self._on_toggle_detach = on_toggle_detach
        self._detached = False

        self._all_cues: list[SubtitleCue] = []
        self._active_final = ""
        self._active_interim = ""
        self._active_speaker: Optional[str] = None
        self._elapsed_ms = 0
        self._show_speaker_labels = True

        self._rendered_cue_count = 0
        self._rendered_window_id = "all"
        self._rendered_query = ""
        self._rendered_speakers = True
        self._had_selection = False
        self._buffer_dirty = False
        self._default_copy_tooltip = "Copy selected text (or entire visible transcript)"

        _install_transcript_css(self)
        self.connect("map", self._on_panel_mapped)

        # Header row: title + time-range filter + Detach/Dock button
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label(xalign=0)
        title.set_markup("<b>Transcript</b>")
        header.pack_start(title, True, True, 0)

        self.window_combo = Gtk.ComboBoxText()
        self.window_combo.set_tooltip_text("Filter visible transcript history by time range")
        for win_id, label in TRANSCRIPT_WINDOWS:
            self.window_combo.append(win_id, label)
        self.window_combo.set_active_id("all")
        self.window_combo.connect("changed", lambda *_a: self._rebuild_buffer())
        header.pack_start(self.window_combo, False, False, 0)

        self.detach_btn = Gtk.Button(label="Detach")
        self.detach_btn.set_tooltip_text("Move transcript panel into its own window")
        self.detach_btn.connect(
            "clicked", lambda *_a: self._on_toggle_detach and self._on_toggle_detach()
        )
        header.pack_start(self.detach_btn, False, False, 0)
        self.pack_start(header, False, False, 0)

        # Filter row: search box + auto-scroll toggle
        filter_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search transcript…")
        self.search_entry.connect("search-changed", lambda *_a: self._rebuild_buffer())
        filter_row.pack_start(self.search_entry, True, True, 0)

        self.autoscroll_check = Gtk.CheckButton(label="Auto-scroll")
        self.autoscroll_check.set_active(True)
        filter_row.pack_start(self.autoscroll_check, False, False, 0)
        self.pack_start(filter_row, False, False, 0)

        # Selectable scrollable transcript view
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_shadow_type(Gtk.ShadowType.IN)
        self.scroll.set_min_content_width(320)
        self.scroll.set_min_content_height(180)
        self.scroll.get_style_context().add_class("transcript-scroll")

        self.text_view = Gtk.TextView()
        self.text_view.set_editable(False)
        self.text_view.set_cursor_visible(True)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_left_margin(8)
        self.text_view.set_right_margin(8)
        self.text_view.set_top_margin(6)
        self.text_view.set_bottom_margin(6)
        self.text_view.get_style_context().add_class("transcript-textview")

        self.buffer = self.text_view.get_buffer()
        self.buffer.create_tag("timestamp", foreground="#b0bdd0")
        self.buffer.create_tag("speaker", foreground="#7cc4ff", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("interim", foreground="#cbd5e1", style=Pango.Style.ITALIC)
        self._live_mark = self.buffer.create_mark(
            "live_tail_start", self.buffer.get_end_iter(), True
        )
        self.buffer.connect("notify::has-selection", self._on_selection_changed)
        self.buffer.connect("mark-set", self._on_buffer_mark_set)

        self.scroll.add(self.text_view)
        self.pack_start(self.scroll, True, True, 0)

        # Footer actions: Copy, Save…, inline status
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.copy_btn = Gtk.Button(label="Copy")
        self.copy_btn.set_tooltip_text(self._default_copy_tooltip)
        self.copy_btn.connect("clicked", self._on_copy_clicked)
        footer.pack_start(self.copy_btn, False, False, 0)

        self.save_btn = Gtk.Button(label="Save…")
        self.save_btn.set_tooltip_text("Save the entire session transcript as .txt, .srt, or .vtt")
        self.save_btn.connect("clicked", self._on_save_clicked)
        footer.pack_start(self.save_btn, False, False, 0)

        self.status_label = Gtk.Label(xalign=1)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.START)
        footer.pack_start(self.status_label, True, True, 0)
        self.pack_start(footer, False, False, 0)

    def set_detached(self, detached: bool) -> None:
        """Update button label/tooltip to match docked vs. detached window state."""
        self._detached = detached
        if detached:
            self.detach_btn.set_label("Dock")
            self.detach_btn.set_tooltip_text("Dock transcript back into subtitle overlay")
        else:
            self.detach_btn.set_label("Detach")
            self.detach_btn.set_tooltip_text("Move transcript panel into its own window")

    def reset(self) -> None:
        """Clear stored cues and reset display for a new session."""
        self._all_cues = []
        self._active_final = ""
        self._active_interim = ""
        self._active_speaker = None
        self._elapsed_ms = 0
        self._rendered_cue_count = 0
        self._had_selection = False
        self._buffer_dirty = False
        self.copy_btn.set_tooltip_text(self._default_copy_tooltip)
        self.status_label.set_text("")
        self.buffer.set_text("")
        self.buffer.move_mark(self._live_mark, self.buffer.get_end_iter())

    def get_export_cues(self) -> list[SubtitleCue]:
        """Return all cues from the beginning of the session plus any open finalized text."""
        return build_export_cues(
            self._all_cues,
            self._active_final,
            self._active_speaker,
            self._elapsed_ms,
        )

    def has_content(self) -> bool:
        """Return True if any transcript text has been recorded in this session."""
        return bool(self._all_cues or self._active_final.strip() or self._active_interim.strip())

    def _window_seconds(self) -> Optional[int]:
        win_id = self.window_combo.get_active_id() or "all"
        if win_id == "all":
            return None
        try:
            return int(win_id)
        except ValueError:
            return None

    def _insert_cue_line(self, cue: SubtitleCue) -> None:
        end_iter = self.buffer.get_end_iter()
        stamp = f"[{format_timestamp_txt(cue.start_ms)}] "
        self.buffer.insert_with_tags_by_name(end_iter, stamp, "timestamp")
        if self._show_speaker_labels and cue.speaker:
            label = (
                cue.speaker
                if cue.speaker.lower().startswith("speaker")
                else f"Speaker {cue.speaker}"
            )
            self.buffer.insert_with_tags_by_name(end_iter, f"[{label}] ", "speaker")
        self.buffer.insert(end_iter, f"{cue.text.strip()}\n")

    def _replace_live_tail(self) -> None:
        live_iter = self.buffer.get_iter_at_mark(self._live_mark)
        end_iter = self.buffer.get_end_iter()
        self.buffer.delete(live_iter, end_iter)

        end_iter = self.buffer.get_end_iter()
        has_final = bool(self._active_final.strip())
        has_interim = bool(self._active_interim.strip())
        if not has_final and not has_interim:
            return

        self.buffer.insert_with_tags_by_name(end_iter, "[LIVE] ", "timestamp")
        if self._show_speaker_labels and self._active_speaker:
            label = (
                self._active_speaker
                if self._active_speaker.lower().startswith("speaker")
                else f"Speaker {self._active_speaker}"
            )
            self.buffer.insert_with_tags_by_name(end_iter, f"[{label}] ", "speaker")
        if has_final:
            self.buffer.insert(end_iter, self._active_final.strip())
        if has_interim:
            sep = " " if has_final else ""
            self.buffer.insert_with_tags_by_name(
                end_iter, f"{sep}{self._active_interim.strip()}", "interim"
            )

    def _maybe_autoscroll(self) -> None:
        if not self.autoscroll_check.get_active() or self.buffer.get_has_selection():
            return
        end_iter = self.buffer.get_end_iter()
        mark = self.buffer.create_mark(None, end_iter, False)
        self.text_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        self.buffer.delete_mark(mark)

    def _rebuild_buffer(self) -> None:
        win_id = self.window_combo.get_active_id() or "all"
        query = self.search_entry.get_text().strip()
        visible = filter_cues(
            self._all_cues,
            window_seconds=self._window_seconds(),
            now_ms=self._elapsed_ms or None,
            search_query=query,
        )
        self.buffer.set_text("")
        for cue in visible:
            self._insert_cue_line(cue)
        self.buffer.move_mark(self._live_mark, self.buffer.get_end_iter())
        if not query:
            self._replace_live_tail()
        self._rendered_cue_count = len(self._all_cues)
        self._rendered_window_id = win_id
        self._rendered_query = query
        self._rendered_speakers = self._show_speaker_labels
        self._maybe_autoscroll()

    def _on_panel_mapped(self, *_args: Any) -> None:
        if self._buffer_dirty:
            self._buffer_dirty = False
            self._flush_buffer()

    def _flush_buffer(self) -> None:
        win_id = self.window_combo.get_active_id() or "all"
        query = self.search_entry.get_text().strip()

        # When filtering by time window and the user is NOT selecting text, refresh
        # so expired lines roll off cleanly. Never wipe an active selection.
        needs_rebuild = (
            win_id != self._rendered_window_id
            or query != self._rendered_query
            or self._show_speaker_labels != self._rendered_speakers
            or len(self._all_cues) < self._rendered_cue_count
            or (win_id != "all" and not self.buffer.get_has_selection())
        )
        if needs_rebuild:
            self._rebuild_buffer()
            return

        # Incremental append path: only touch live tail and new cues.
        new_cues = self._all_cues[self._rendered_cue_count :]
        if new_cues:
            live_iter = self.buffer.get_iter_at_mark(self._live_mark)
            self.buffer.delete(live_iter, self.buffer.get_end_iter())
            for cue in new_cues:
                if not query or filter_cues([cue], search_query=query):
                    self._insert_cue_line(cue)
            self.buffer.move_mark(self._live_mark, self.buffer.get_end_iter())
            self._rendered_cue_count = len(self._all_cues)

        if not query:
            self._replace_live_tail()
        self._maybe_autoscroll()

    def update_data(
        self,
        cues: list[SubtitleCue],
        active_final: str,
        active_interim: str,
        active_speaker: Optional[str],
        *,
        elapsed_ms: int = 0,
        show_speaker_labels: bool = True,
    ) -> None:
        """Incrementally update live transcript without clobbering active text selection."""
        self._all_cues = list(cues)
        self._active_final = active_final
        self._active_interim = active_interim
        self._active_speaker = active_speaker
        if elapsed_ms > 0:
            self._elapsed_ms = elapsed_ms
        elif cues:
            self._elapsed_ms = max(self._elapsed_ms, max(c.end_ms for c in cues))
        self._show_speaker_labels = bool(show_speaker_labels)

        # Defer GTK TextBuffer churn while hidden/collapsed; full history is retained.
        if not self.get_mapped():
            self._buffer_dirty = True
            return

        self._buffer_dirty = False
        self._flush_buffer()

    def _on_selection_changed(self, *_args: Any) -> None:
        self._sync_selection_feedback()

    def _on_buffer_mark_set(
        self, _buf: Gtk.TextBuffer, _location: Gtk.TextIter, mark: Gtk.TextMark
    ) -> None:
        if mark.get_name() in ("insert", "selection_bound"):
            self._sync_selection_feedback()

    def _sync_selection_feedback(self) -> None:
        if self.buffer.get_has_selection():
            start, end = self.buffer.get_selection_bounds()
            count = abs(end.get_offset() - start.get_offset())
            self._had_selection = True
            self.status_label.set_text(_format_selection_status(count))
            noun = "character" if count == 1 else "characters"
            self.copy_btn.set_tooltip_text(f"Copy {count} selected {noun}")
        elif self._had_selection:
            self._had_selection = False
            if self.status_label.get_text().endswith("selected"):
                self.status_label.set_text("")
            self.copy_btn.set_tooltip_text(self._default_copy_tooltip)

    def _on_copy_clicked(self, _btn: Gtk.Button) -> None:
        had_selection = bool(self.buffer.get_has_selection())
        if had_selection:
            start, end = self.buffer.get_selection_bounds()
        else:
            start, end = self.buffer.get_start_iter(), self.buffer.get_end_iter()
        text = self.buffer.get_text(start, end, False)
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()
        if not text:
            self.status_label.set_text("")
        elif had_selection:
            count = len(text)
            noun = "char" if count == 1 else "chars"
            self.status_label.set_text(f"Copied {count} {noun}")
        else:
            self.status_label.set_text("Copied all")

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        export_cues = self.get_export_cues()
        if not export_cues:
            self.status_label.set_text("Nothing to save yet")
            return
        toplevel = self.get_toplevel()
        parent = toplevel if isinstance(toplevel, Gtk.Window) else None
        try:
            saved_path = _prompt_save_transcript(
                parent, export_cues, include_speakers=self._show_speaker_labels
            )
            if saved_path:
                self.status_label.set_text(f"Saved {os.path.basename(saved_path)}")
        except OSError as exc:
            logger.error("Failed to save transcript: %s", exc)
            self.status_label.set_text(f"Save failed: {exc}")


class SubtitleOverlay(Gtk.Window):
    """Draggable, translucent, always-on-top live subtitle overlay bar with side panel."""

    def __init__(
        self,
        *,
        font_size: int = 20,
        opacity: float = 0.82,
        show_speaker_labels: bool = True,
        on_source_selected: Optional[Callable[[str], None]] = None,
        on_pause_toggle: Optional[Callable[[], None]] = None,
        on_stop: Optional[Callable[[], None]] = None,
        on_open_studio: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_title("Vocalinux Live Subtitles")
        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_app_paintable(True)
        self.set_default_size(760, 108)
        self.stick()

        self._font_size = max(12, min(42, int(font_size)))
        self._bg_opacity = max(0.3, min(1.0, float(opacity)))
        self._show_speaker_labels = bool(show_speaker_labels)
        self._on_source_selected = on_source_selected
        self._on_pause_toggle = on_pause_toggle
        self._on_stop = on_stop
        self._on_open_studio = on_open_studio
        self._syncing_source = False
        self._syncing_panel_toggle = False
        self._panel_detached = False
        self._detached_window: Optional[Gtk.Window] = None
        self._elapsed_ms = 0
        self._compact_width = 760

        screen = self.get_screen()
        visual = screen.get_rgba_visual() if screen is not None else None
        if visual is not None and screen.is_composited():
            self.set_visual(visual)

        self.connect("draw", self._on_draw_background)

        root_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        root_hbox.set_margin_top(8)
        root_hbox.set_margin_bottom(10)
        root_hbox.set_margin_start(14)
        root_hbox.set_margin_end(14)
        self.add(root_hbox)

        # Left side: draggable caption bar
        drag_box = Gtk.EventBox()
        drag_box.set_visible_window(False)
        drag_box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        drag_box.connect("button-press-event", self._on_button_press)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        drag_box.add(outer)
        root_hbox.pack_start(drag_box, True, True, 0)

        # Compact live control strip
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.status_label = Gtk.Label()
        self.status_label.set_markup("<span foreground='#26a269' weight='bold'>● LIVE</span>")
        bar.pack_start(self.status_label, False, False, 0)

        self.elapsed_label = Gtk.Label(label="00:00")
        self.elapsed_label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(0.85, 0.88, 0.92, 0.9))
        bar.pack_start(self.elapsed_label, False, False, 0)

        self.level_bar = Gtk.LevelBar()
        self.level_bar.set_min_value(0.0)
        self.level_bar.set_max_value(100.0)
        self.level_bar.set_size_request(68, 8)
        self.level_bar.set_valign(Gtk.Align.CENTER)
        bar.pack_start(self.level_bar, False, False, 0)

        self.source_combo = Gtk.ComboBoxText()
        self.source_combo.set_tooltip_text("Switch audio source live")
        self.source_combo.set_size_request(200, -1)
        for cell in self.source_combo.get_cells():
            cell.set_property("ellipsize", Pango.EllipsizeMode.END)
            cell.set_property("width-chars", 18)
            cell.set_property("max-width-chars", 22)
        self.source_combo.connect("changed", self._on_source_combo_changed)
        bar.pack_start(self.source_combo, True, True, 0)

        self.transcript_toggle = Gtk.ToggleButton(label="Transcript")
        self.transcript_toggle.set_relief(Gtk.ReliefStyle.NONE)
        self.transcript_toggle.set_tooltip_text(
            "Show/hide transcript history side panel (detachable & savable)"
        )
        self.transcript_toggle.connect("toggled", self._on_transcript_toggled)
        bar.pack_start(self.transcript_toggle, False, False, 0)

        self.pause_btn = Gtk.Button(label="Pause")
        self.pause_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.pause_btn.connect(
            "clicked", lambda *_a: self._on_pause_toggle and self._on_pause_toggle()
        )
        bar.pack_start(self.pause_btn, False, False, 0)

        self.stop_btn = Gtk.Button(label="Stop")
        self.stop_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.stop_btn.connect("clicked", lambda *_a: self._on_stop and self._on_stop())
        bar.pack_start(self.stop_btn, False, False, 0)

        self.studio_btn = Gtk.Button(label="Studio")
        self.studio_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.studio_btn.set_tooltip_text("Show Subtitle & Screen Recording Studio")
        self.studio_btn.connect(
            "clicked", lambda *_a: self._on_open_studio and self._on_open_studio()
        )
        bar.pack_start(self.studio_btn, False, False, 0)

        outer.pack_start(bar, False, False, 0)

        # Live caption label
        self.caption_label = Gtk.Label(xalign=0.5, yalign=0.5, wrap=True)
        self.caption_label.set_justify(Gtk.Justification.CENTER)
        self.caption_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.caption_label.set_max_width_chars(80)
        self.caption_label.set_selectable(False)
        self._apply_font()
        self.caption_label.set_markup(
            "<span foreground='#9ca3af' style='italic'>Waiting for speech…</span>"
        )
        outer.pack_start(self.caption_label, True, True, 0)

        # Right side: collapsible transcript history side panel (hidden by default)
        self._side_panel_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._side_panel_slot.set_size_request(380, 280)
        self._side_panel_slot.set_no_show_all(True)
        self._side_panel_slot.hide()

        self._transcript_panel = TranscriptPanel(on_toggle_detach=self._toggle_detach_panel)
        self._side_panel_slot.pack_start(self._transcript_panel, True, True, 0)
        root_hbox.pack_start(self._side_panel_slot, False, False, 0)

        self._reposition_bottom_center()

    def _on_draw_background(self, widget: Gtk.Widget, cr: Any) -> bool:
        alloc = widget.get_allocation()
        w, h = float(alloc.width), float(alloc.height)
        r = 12.0
        cr.set_operator(1)  # CAIRO_OPERATOR_SOURCE -> clear alpha
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(2)  # CAIRO_OPERATOR_OVER
        cr.new_sub_path()
        cr.arc(w - r, r, r, -1.5707963, 0.0)
        cr.arc(w - r, h - r, r, 0.0, 1.5707963)
        cr.arc(r, h - r, r, 1.5707963, 3.1415926)
        cr.arc(r, r, r, 3.1415926, 4.7123889)
        cr.close_path()
        cr.set_source_rgba(0.08, 0.09, 0.12, self._bg_opacity)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.14)
        cr.set_line_width(1.0)
        cr.stroke()
        return False

    def _on_button_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 1:
            self.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _reposition_bottom_center(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        monitor = display.get_primary_monitor()
        if monitor is None and display.get_n_monitors() > 0:
            monitor = display.get_monitor(0)
        if monitor is None:
            return
        geom = monitor.get_geometry()
        width = min(820, max(480, geom.width - 120))
        self._compact_width = width
        self.set_default_size(width, 112)
        x = geom.x + (geom.width - width) // 2
        y = geom.y + geom.height - 170
        self.move(x, y)

    def _apply_font(self) -> None:
        desc = Pango.FontDescription.from_string(f"Sans {self._font_size}")
        self.caption_label.override_font(desc)
        self.caption_label.override_color(Gtk.StateFlags.NORMAL, Gdk.RGBA(1.0, 1.0, 1.0, 0.98))

    def set_appearance(
        self,
        *,
        font_size: Optional[int] = None,
        opacity: Optional[float] = None,
        show_speaker_labels: Optional[bool] = None,
    ) -> None:
        """Update font size, background opacity, and speaker label visibility live."""
        if font_size is not None:
            self._font_size = max(12, min(42, int(font_size)))
            self._apply_font()
        if opacity is not None:
            self._bg_opacity = max(0.3, min(1.0, float(opacity)))
            self.queue_draw()
        if show_speaker_labels is not None:
            self._show_speaker_labels = bool(show_speaker_labels)

    def set_sources(self, sources: list[AudioSource], active_id: str) -> None:
        """Refresh the inline audio-source dropdown without triggering a switch."""
        self._syncing_source = True
        try:
            self.source_combo.remove_all()
            for src in sources:
                self.source_combo.append(src.id, src.label)
            if not self.source_combo.set_active_id(active_id) and sources:
                self.source_combo.set_active(0)
        finally:
            self._syncing_source = False

    def set_active_source_id(self, source_id: str) -> None:
        """Reflect an audio-source change made in the Studio window."""
        self._syncing_source = True
        try:
            self.source_combo.set_active_id(source_id)
        finally:
            self._syncing_source = False

    def _on_source_combo_changed(self, combo: Gtk.ComboBoxText) -> None:
        if self._syncing_source:
            return
        source_id = combo.get_active_id()
        if source_id and self._on_source_selected is not None:
            self._on_source_selected(source_id)

    def update_status(self, state: str, *, recording_screen: bool, saving: bool = False) -> None:
        """Update status dot and Pause/Resume label."""
        if state == "paused":
            self.status_label.set_markup(
                "<span foreground='#e5a50a' weight='bold'>❚❚ PAUSED</span>"
            )
            self.pause_btn.set_label("Resume")
        elif state == "running":
            if recording_screen:
                self.status_label.set_markup(
                    "<span foreground='#e01b24' weight='bold'>● REC</span>"
                )
            else:
                self.status_label.set_markup(
                    "<span foreground='#26a269' weight='bold'>● LIVE</span>"
                )
            self.pause_btn.set_label("Pause")
        elif state == "preparing":
            self.status_label.set_markup("<span foreground='#7cc4ff' weight='bold'>… INIT</span>")
        elif state == "stopping":
            text = "… SAVING" if (recording_screen or saving) else "… STOPPING"
            self.status_label.set_markup(f"<span foreground='#e5a50a' weight='bold'>{text}</span>")
        else:
            self.status_label.set_markup("<span foreground='#9ca3af' weight='bold'>○ IDLE</span>")

    @property
    def is_transcript_detached(self) -> bool:
        """Return True when the transcript panel is open in its own detached window."""
        return self._panel_detached and self._detached_window is not None

    def reset_transcript_panel(self) -> None:
        """Clear transcript history when starting a fresh session."""
        self._elapsed_ms = 0
        self._transcript_panel.reset()

    def open_detached_transcript_window(self) -> None:
        """Pop the transcript history panel out into a standalone window."""
        if not self._panel_detached:
            self._detach_transcript_panel()
        elif self._detached_window is not None:
            self._detached_window.show_all()
            self._detached_window.present()
        self._syncing_panel_toggle = True
        try:
            self.transcript_toggle.set_active(True)
        finally:
            self._syncing_panel_toggle = False

    def _on_transcript_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._syncing_panel_toggle:
            return
        active = button.get_active()
        if self._panel_detached and self._detached_window is not None:
            if active:
                self._detached_window.show_all()
                self._detached_window.present()
            else:
                self._detached_window.hide()
            return
        if active:
            self._side_panel_slot.set_no_show_all(False)
            self._side_panel_slot.show_all()
            # Allow clicking/selecting text and Ctrl+C while the side panel is visible.
            self.set_accept_focus(True)
        else:
            self._side_panel_slot.hide()
            self._side_panel_slot.set_no_show_all(True)
            self.set_accept_focus(False)
            self.resize(self._compact_width, 112)

    def _toggle_detach_panel(self) -> None:
        if self._panel_detached:
            self._dock_transcript_panel(show=True)
        else:
            self._detach_transcript_panel()

    def _ensure_detached_window(self) -> Gtk.Window:
        if self._detached_window is not None:
            return self._detached_window
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title("Vocalinux — Live Transcript")
        win.set_default_size(620, 480)
        win.set_accept_focus(True)
        win.connect("delete-event", self._on_detached_window_closed)
        self._detached_window = win
        return win

    def _detach_transcript_panel(self) -> None:
        if self._panel_detached:
            return
        parent = self._transcript_panel.get_parent()
        if parent is not None:
            parent.remove(self._transcript_panel)
        self._side_panel_slot.hide()
        self._side_panel_slot.set_no_show_all(True)
        self.set_accept_focus(False)
        self.resize(self._compact_width, 112)

        win = self._ensure_detached_window()
        win.add(self._transcript_panel)
        self._panel_detached = True
        self._transcript_panel.set_detached(True)
        win.show_all()
        win.present()

        self._syncing_panel_toggle = True
        try:
            self.transcript_toggle.set_active(True)
        finally:
            self._syncing_panel_toggle = False

    def _dock_transcript_panel(self, *, show: bool) -> None:
        if not self._panel_detached:
            return
        if self._detached_window is not None:
            parent = self._transcript_panel.get_parent()
            if parent is not None:
                parent.remove(self._transcript_panel)
            self._detached_window.hide()
        self._side_panel_slot.pack_start(self._transcript_panel, True, True, 0)
        self._panel_detached = False
        self._transcript_panel.set_detached(False)

        if show:
            self._side_panel_slot.set_no_show_all(False)
            self._side_panel_slot.show_all()
            self.set_accept_focus(True)
        else:
            self._side_panel_slot.hide()
            self._side_panel_slot.set_no_show_all(True)
            self.set_accept_focus(False)
            self.resize(self._compact_width, 112)

        self._syncing_panel_toggle = True
        try:
            self.transcript_toggle.set_active(show)
        finally:
            self._syncing_panel_toggle = False

    def _on_detached_window_closed(self, _win: Gtk.Window, _event: Gdk.Event) -> bool:
        # Preserve transcript history and dock back hidden instead of destroying the widget.
        self._dock_transcript_panel(show=False)
        return True

    def destroy_all(self) -> None:
        """Destroy both the overlay and any detached transcript window."""
        if self._detached_window is not None:
            try:
                self._detached_window.destroy()
            except Exception:
                pass
            self._detached_window = None
        try:
            self.destroy()
        except Exception:
            pass

    def update_elapsed(self, seconds: float) -> None:
        self._elapsed_ms = max(0, int(seconds * 1000))
        self.elapsed_label.set_text(_format_elapsed(seconds))

    def update_level(self, level: float) -> None:
        self.level_bar.set_value(max(0.0, min(100.0, level)))

    def update_subtitle(
        self,
        cues: list[SubtitleCue],
        active_final: str,
        active_interim: str,
        active_speaker: Optional[str],
    ) -> None:
        markup = build_subtitle_markup(
            cues,
            active_final,
            active_interim,
            active_speaker,
            show_speaker_labels=self._show_speaker_labels,
        )
        self.caption_label.set_markup(markup)
        self._transcript_panel.update_data(
            cues,
            active_final,
            active_interim,
            active_speaker,
            elapsed_ms=self._elapsed_ms,
            show_speaker_labels=self._show_speaker_labels,
        )


class SubtitleStudioWindow(Gtk.Window):
    """Control window for Live Subtitles, Screen Recording, and Live Audio Switching."""

    def __init__(
        self,
        config_manager: Any,
        speech_engine: Any,
        *,
        on_open_settings: Optional[Callable[[str], None]] = None,
        on_session_active_changed: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__(title="Vocalinux — Live Subtitles & Screen Recording")
        self.config_manager = config_manager
        self.speech_engine = speech_engine
        self._on_open_settings = on_open_settings
        self._on_session_active_changed = on_session_active_changed
        self.set_default_size(680, 620)
        self.set_border_width(14)

        self._sources: list[AudioSource] = [default_audio_source()]
        self._session: Optional[SubtitleRecordingSession] = None
        self._last_result: Optional[SessionResult] = None
        self._syncing_source = False
        self._latest_transcript_state: tuple[list[SubtitleCue], str, str, Optional[str]] = (
            [],
            "",
            "",
            None,
        )
        self._studio_transcript_dirty = False
        self._destroyed = False

        self._overlay = SubtitleOverlay(
            font_size=int(self.config_manager.get("subtitle", "font_size", 20)),
            opacity=float(self.config_manager.get("subtitle", "opacity", 0.82)),
            show_speaker_labels=bool(
                self.config_manager.get("subtitle", "show_speaker_labels", True)
            ),
            on_source_selected=self._on_source_selected_id,
            on_pause_toggle=self._on_pause_resume_clicked,
            on_stop=self._on_stop_clicked,
            on_open_studio=self._present_studio,
        )

        self._build_ui()
        # Populate immediately with system default, then discover real devices off the UI thread.
        self._apply_audio_sources(self._sources)
        self._refresh_audio_sources_async()
        self._refresh_soniox_status()
        self.connect("map", self._on_studio_mapped)
        self.connect("delete-event", self._on_delete_event)

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(root)

        # Header / live status
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.state_label = Gtk.Label(xalign=0)
        self.state_label.set_markup("<b>Ready</b> — choose an audio source and mode to start")
        header.pack_start(self.state_label, True, True, 0)

        self.elapsed_label = Gtk.Label(label="00:00")
        header.pack_start(self.elapsed_label, False, False, 0)

        self.level_bar = Gtk.LevelBar()
        self.level_bar.set_min_value(0.0)
        self.level_bar.set_max_value(100.0)
        self.level_bar.set_size_request(110, 10)
        self.level_bar.set_valign(Gtk.Align.CENTER)
        header.pack_start(self.level_bar, False, False, 0)
        root.pack_start(header, False, False, 0)

        # Audio Source (always live-switchable)
        audio_frame = Gtk.Frame(label="Audio Source (switchable live during recording)")
        audio_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        audio_box.set_border_width(10)
        self.source_combo = Gtk.ComboBoxText()
        self.source_combo.connect("changed", self._on_studio_source_changed)
        audio_box.pack_start(self.source_combo, True, True, 0)

        refresh_btn = Gtk.Button(label="Refresh")
        refresh_btn.set_tooltip_text("Re-scan microphones and system audio monitors")
        refresh_btn.connect("clicked", lambda *_a: self._refresh_audio_sources())
        audio_box.pack_start(refresh_btn, False, False, 0)
        audio_frame.add(audio_box)
        root.pack_start(audio_frame, False, False, 0)

        # Mode & Transcription Engine
        opts_frame = Gtk.Frame(label="Mode & Transcription")
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        grid.set_border_width(10)
        opts_frame.add(grid)

        row = 0
        grid.attach(Gtk.Label(label="Mode:", xalign=0), 0, row, 1, 1)
        self.mode_combo = Gtk.ComboBoxText()
        self.mode_combo.append(
            "subtitle_ephemeral", "Live Subtitles Only (no recording, no saving)"
        )
        self.mode_combo.append("subtitle_save", "Live Subtitles + Save Transcript")
        self.mode_combo.append("record_and_subtitle", "Screen Recording + Live Subtitles")
        saved_record = bool(self.config_manager.get("subtitle", "record_screen", True))
        saved_transcript = bool(self.config_manager.get("subtitle", "save_transcript", True))
        if saved_record:
            initial_mode = "record_and_subtitle"
        elif saved_transcript:
            initial_mode = "subtitle_save"
        else:
            initial_mode = "subtitle_ephemeral"
        self.mode_combo.set_active_id(initial_mode)
        self.mode_combo.connect("changed", self._on_mode_changed)
        grid.attach(self.mode_combo, 1, row, 2, 1)

        row += 1
        grid.attach(Gtk.Label(label="Engine:", xalign=0), 0, row, 1, 1)
        self.engine_combo = Gtk.ComboBoxText()
        active_engine = getattr(self.speech_engine, "engine", "openrouter")
        self.engine_combo.append("active", f"Active engine ({active_engine})")
        self.engine_combo.append("soniox", "Soniox Real-time (streaming)")
        saved_use_soniox = bool(
            self.config_manager.get("subtitle", "use_soniox_when_configured", True)
        )
        has_soniox_key = bool(
            resolve_soniox_api_key(getattr(self.speech_engine, "soniox_api_key", ""))
        )
        self.engine_combo.set_active_id(
            "soniox"
            if (active_engine == "soniox" or (saved_use_soniox and has_soniox_key))
            else "active"
        )
        self.engine_combo.connect("changed", lambda *_a: self._refresh_soniox_status())
        grid.attach(self.engine_combo, 1, row, 1, 1)

        config_soniox_btn = Gtk.Button(label="Configure…")
        config_soniox_btn.set_tooltip_text("Open Settings → Speech Model to configure Soniox")
        config_soniox_btn.connect(
            "clicked",
            lambda *_a: self._on_open_settings and self._on_open_settings("model"),
        )
        grid.attach(config_soniox_btn, 2, row, 1, 1)

        row += 1
        self.soniox_hint_label = Gtk.Label(xalign=0, wrap=True)
        self.soniox_hint_label.set_line_wrap(True)
        grid.attach(self.soniox_hint_label, 1, row, 2, 1)

        row += 1
        grid.attach(Gtk.Label(label="Language:", xalign=0), 0, row, 1, 1)
        self.lang_combo = Gtk.ComboBoxText()
        for code, info in SUPPORTED_LANGUAGES.items():
            label = (
                info["name"]
                if isinstance(info, dict) and isinstance(info.get("name"), str)
                else code
            )
            self.lang_combo.append(code, str(label))
        saved_lang = self.config_manager.get("speech_recognition", "language", "auto")
        if not self.lang_combo.set_active_id(saved_lang):
            self.lang_combo.set_active_id("auto")
        grid.attach(self.lang_combo, 1, row, 1, 1)

        self.speaker_check = Gtk.CheckButton(label="Speaker labels (Soniox)")
        self.speaker_check.set_active(
            bool(self.config_manager.get("subtitle", "show_speaker_labels", True))
        )
        self.speaker_check.connect("toggled", self._on_appearance_changed)
        grid.attach(self.speaker_check, 2, row, 1, 1)

        root.pack_start(opts_frame, False, False, 0)

        # Screen Recording Settings
        self.rec_frame = Gtk.Frame(label="Screen Recording & Output")
        rec_grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        rec_grid.set_border_width(10)
        self.rec_frame.add(rec_grid)

        backend_id, backend_desc = detect_screen_recorder_backend()
        backend_color = "#26a269" if backend_id else "#e5a50a"
        self.backend_label = Gtk.Label(xalign=0, wrap=True)
        self.backend_label.set_markup(
            f"<span foreground='{backend_color}'>Backend:</span> {html.escape(backend_desc)}"
        )
        rec_grid.attach(self.backend_label, 0, 0, 3, 1)

        rec_grid.attach(Gtk.Label(label="Format:", xalign=0), 0, 1, 1, 1)
        self.format_combo = Gtk.ComboBoxText()
        self.format_combo.append("mkv", "MKV (recommended — resilient, native SRT)")
        self.format_combo.append("mp4", "MP4 (H.264 + AAC + mov_text)")
        saved_fmt = self.config_manager.get("subtitle", "container_format", "mkv")
        self.format_combo.set_active_id("mp4" if saved_fmt == "mp4" else "mkv")
        rec_grid.attach(self.format_combo, 1, 1, 2, 1)

        self.embed_subs_check = Gtk.CheckButton(label="Embed subtitle track into video")
        self.embed_subs_check.set_active(
            bool(self.config_manager.get("subtitle", "embed_subtitles", True))
        )
        rec_grid.attach(self.embed_subs_check, 0, 2, 2, 1)

        self.save_transcript_check = Gtk.CheckButton(label="Save .srt / .vtt / .txt files")
        self.save_transcript_check.set_active(
            bool(self.config_manager.get("subtitle", "save_transcript", True))
        )
        rec_grid.attach(self.save_transcript_check, 2, 2, 1, 1)

        rec_grid.attach(Gtk.Label(label="Output folder:", xalign=0), 0, 3, 1, 1)
        self.output_chooser = Gtk.FileChooserButton(
            title="Select Recording Output Folder",
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        initial_dir = self.config_manager.get("subtitle", "output_dir", "") or DEFAULT_OUTPUT_DIR
        if os.path.isdir(initial_dir):
            self.output_chooser.set_current_folder(initial_dir)
        rec_grid.attach(self.output_chooser, 1, 3, 2, 1)

        root.pack_start(self.rec_frame, False, False, 0)

        # Overlay Appearance
        look_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        look_box.pack_start(Gtk.Label(label="Subtitle font size:"), False, False, 0)
        self.font_spin = Gtk.SpinButton.new_with_range(12, 42, 1)
        self.font_spin.set_value(int(self.config_manager.get("subtitle", "font_size", 20)))
        self.font_spin.connect("value-changed", self._on_appearance_changed)
        look_box.pack_start(self.font_spin, False, False, 0)

        look_box.pack_start(Gtk.Label(label="Opacity:"), False, False, 0)
        self.opacity_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.3, 1.0, 0.05)
        self.opacity_scale.set_value(float(self.config_manager.get("subtitle", "opacity", 0.82)))
        self.opacity_scale.set_draw_value(False)
        self.opacity_scale.set_size_request(110, -1)
        self.opacity_scale.connect("value-changed", self._on_appearance_changed)
        look_box.pack_start(self.opacity_scale, False, False, 0)

        self.overlay_toggle = Gtk.CheckButton(label="Show overlay")
        self.overlay_toggle.set_active(True)
        self.overlay_toggle.connect("toggled", self._on_overlay_toggled)
        look_box.pack_end(self.overlay_toggle, False, False, 0)
        root.pack_start(look_box, False, False, 0)

        # Live Transcript View
        trans_frame = Gtk.Frame(label="Live Transcript")
        trans_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        trans_box.set_border_width(8)
        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.set_min_content_height(150)
        self.transcript_view = Gtk.TextView()
        self.transcript_view.set_editable(False)
        self.transcript_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.transcript_buffer = self.transcript_view.get_buffer()
        scroll.add(self.transcript_view)
        trans_box.pack_start(scroll, True, True, 0)

        trans_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        copy_btn = Gtk.Button(label="Copy Transcript")
        copy_btn.connect("clicked", self._on_copy_transcript)
        trans_actions.pack_start(copy_btn, False, False, 0)

        save_tx_btn = Gtk.Button(label="Save…")
        save_tx_btn.set_tooltip_text("Save entire transcript as .txt, .srt, or .vtt")
        save_tx_btn.connect("clicked", self._on_save_transcript_clicked)
        trans_actions.pack_start(save_tx_btn, False, False, 0)

        popout_btn = Gtk.Button(label="Transcript Window")
        popout_btn.set_tooltip_text("Open detachable live transcript history window")
        popout_btn.connect("clicked", lambda *_a: self._overlay.open_detached_transcript_window())
        trans_actions.pack_start(popout_btn, False, False, 0)

        self.open_output_btn = Gtk.Button(label="Open Output Folder")
        self.open_output_btn.connect("clicked", self._on_open_output_folder)
        trans_actions.pack_start(self.open_output_btn, False, False, 0)

        clear_btn = Gtk.Button(label="Clear")
        clear_btn.connect("clicked", lambda *_a: self.transcript_buffer.set_text(""))
        trans_actions.pack_end(clear_btn, False, False, 0)
        trans_box.pack_start(trans_actions, False, False, 0)

        trans_frame.add(trans_box)
        root.pack_start(trans_frame, True, True, 0)

        # Primary Actions
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.start_btn = Gtk.Button(label="Start Recording & Subtitles")
        self.start_btn.get_style_context().add_class("suggested-action")
        self.start_btn.connect("clicked", self._on_start_clicked)
        actions.pack_start(self.start_btn, True, True, 0)

        self.pause_btn = Gtk.Button(label="Pause")
        self.pause_btn.set_sensitive(False)
        self.pause_btn.connect("clicked", lambda *_a: self._on_pause_resume_clicked())
        actions.pack_start(self.pause_btn, False, False, 0)

        self.stop_btn = Gtk.Button(label="Stop")
        self.stop_btn.get_style_context().add_class("destructive-action")
        self.stop_btn.set_sensitive(False)
        self.stop_btn.connect("clicked", lambda *_a: self._on_stop_clicked())
        actions.pack_start(self.stop_btn, False, False, 0)

        root.pack_start(actions, False, False, 0)
        self._update_mode_ui()

    def _present_studio(self) -> None:
        self.show_all()
        self._update_mode_ui()
        self.deiconify()
        self.present()

    def _refresh_soniox_status(self) -> None:
        want_soniox = self.engine_combo.get_active_id() == "soniox"
        api_key = resolve_soniox_api_key(getattr(self.speech_engine, "soniox_api_key", ""))
        if want_soniox and not api_key:
            self.soniox_hint_label.set_markup(
                "<span foreground='#e5a50a'>⚠ Set Soniox API key in Settings → Speech Model "
                "or SONIOX_API_KEY env var.</span>"
            )
        elif want_soniox:
            model = getattr(self.speech_engine, "soniox_model", "stt-rt-v6")
            self.soniox_hint_label.set_markup(
                f"<span foreground='#26a269'>✓ Soniox ready ({html.escape(model)})</span>"
            )
        else:
            self.soniox_hint_label.set_text(
                "Uses chunked transcription with your configured speech engine."
            )

    def _apply_audio_sources(self, sources: list[AudioSource]) -> None:
        if self._destroyed:
            return
        saved_id = (
            self._session.current_source.id
            if self._session is not None
            else self.config_manager.get("subtitle", "audio_source_id", "default")
        )
        self._sources = sources or [default_audio_source()]
        self._syncing_source = True
        try:
            self.source_combo.remove_all()
            for src in self._sources:
                self.source_combo.append(src.id, src.label)
            if not self.source_combo.set_active_id(saved_id) and self._sources:
                self.source_combo.set_active(0)
            active_id = self.source_combo.get_active_id() or "default"
        finally:
            self._syncing_source = False
        self._overlay.set_sources(self._sources, active_id)

    def _refresh_audio_sources_async(self) -> None:
        def _apply_on_main(sources: list[AudioSource]) -> bool:
            self._apply_audio_sources(sources)
            return False

        def _worker() -> None:
            sources = list_audio_sources()
            GLib.idle_add(_apply_on_main, sources)

        threading.Thread(target=_worker, name="audio-source-scan", daemon=True).start()

    def _refresh_audio_sources(self) -> None:
        self._refresh_audio_sources_async()

    def _get_source_by_id(self, source_id: str) -> AudioSource:
        for src in self._sources:
            if src.id == source_id:
                return src
        return default_audio_source()

    def _on_studio_source_changed(self, combo: Gtk.ComboBoxText) -> None:
        if self._syncing_source:
            return
        source_id = combo.get_active_id()
        if source_id:
            self._on_source_selected_id(source_id)

    def _on_source_selected_id(self, source_id: str) -> None:
        src = self._get_source_by_id(source_id)
        self.config_manager.set("subtitle", "audio_source_id", src.id)
        self.config_manager.save_config()

        self._syncing_source = True
        try:
            self.source_combo.set_active_id(src.id)
        finally:
            self._syncing_source = False
        self._overlay.set_active_source_id(src.id)

        if self._session is not None:
            self._session.switch_audio_source(src)

    def _selected_mode_flags(self) -> tuple[bool, bool]:
        """Return ``(record_screen, save_transcript)`` for the selected Mode."""
        mode = self.mode_combo.get_active_id() or "subtitle_ephemeral"
        if mode == "record_and_subtitle":
            return True, bool(self.save_transcript_check.get_active())
        if mode == "subtitle_save":
            return False, True
        return False, False

    def _on_mode_changed(self, _combo: Gtk.ComboBoxText) -> None:
        self._update_mode_ui()

    def _update_mode_ui(self) -> None:
        rec, save_tx = self._selected_mode_flags()
        needs_disk = rec or save_tx
        self.rec_frame.set_visible(needs_disk)
        self.backend_label.set_visible(rec)
        self.format_combo.set_sensitive(rec)
        self.embed_subs_check.set_sensitive(rec)
        self.save_transcript_check.set_sensitive(rec)
        self.output_chooser.set_sensitive(needs_disk)
        self.open_output_btn.set_sensitive(needs_disk)
        running = self._session is not None and self._session.state in (
            "preparing",
            "running",
            "paused",
            "stopping",
        )
        if not running:
            if rec:
                self.start_btn.set_label("Start Recording & Subtitles")
                self.stop_btn.set_label("Stop & Save")
            elif save_tx:
                self.start_btn.set_label("Start Live Subtitles")
                self.stop_btn.set_label("Stop & Save")
            else:
                self.start_btn.set_label("Start Live Subtitles")
                self.stop_btn.set_label("Stop")

    def _on_appearance_changed(self, *_args: Any) -> None:
        font_size = int(self.font_spin.get_value())
        opacity = float(self.opacity_scale.get_value())
        speakers = bool(self.speaker_check.get_active())
        self.config_manager.set("subtitle", "font_size", font_size)
        self.config_manager.set("subtitle", "opacity", opacity)
        self.config_manager.set("subtitle", "show_speaker_labels", speakers)
        self.config_manager.save_config()
        self._overlay.set_appearance(
            font_size=font_size,
            opacity=opacity,
            show_speaker_labels=speakers,
        )

    def _on_overlay_toggled(self, check: Gtk.CheckButton) -> None:
        if check.get_active() and self._session is not None:
            self._overlay.show_all()
        else:
            self._overlay.hide()

    def _save_preferences(self) -> None:
        rec, save_tx = self._selected_mode_flags()
        self.config_manager.set("subtitle", "record_screen", rec)
        self.config_manager.set(
            "subtitle", "container_format", self.format_combo.get_active_id() or "mkv"
        )
        self.config_manager.set("subtitle", "embed_subtitles", self.embed_subs_check.get_active())
        self.config_manager.set("subtitle", "save_transcript", save_tx)
        chosen_dir = self.output_chooser.get_filename()
        if chosen_dir:
            self.config_manager.set("subtitle", "output_dir", chosen_dir)
        self.config_manager.set(
            "subtitle",
            "use_soniox_when_configured",
            self.engine_combo.get_active_id() == "soniox",
        )
        self.config_manager.save_config()

    def _notify_session_active(self, active: bool) -> None:
        if self._on_session_active_changed is not None:
            try:
                self._on_session_active_changed(active)
            except Exception:
                logger.debug("on_session_active_changed callback raised", exc_info=True)

    @property
    def is_session_active(self) -> bool:
        """Return True when a live subtitle or recording session is active."""
        return self._session is not None and self._session.state in (
            "preparing",
            "running",
            "paused",
            "stopping",
        )

    def start_live_subtitles_only(self) -> None:
        """Start floating live subtitles immediately with no screen recording or disk saving."""
        self.mode_combo.set_active_id("subtitle_ephemeral")
        self.overlay_toggle.set_active(True)
        self._update_mode_ui()
        self._start_session(record_screen=False, save_transcript=False, embed_subtitles=False)

    def stop_active_session(self) -> None:
        """Stop the currently running session, if any."""
        self._on_stop_clicked()

    def _on_start_clicked(self, _btn: Gtk.Button) -> None:
        self._save_preferences()
        record_screen, save_transcript = self._selected_mode_flags()
        self._start_session(
            record_screen=record_screen,
            save_transcript=save_transcript,
            embed_subtitles=(record_screen and self.embed_subs_check.get_active()),
        )

    def _start_session(
        self,
        *,
        record_screen: bool,
        save_transcript: bool,
        embed_subtitles: bool,
    ) -> None:
        if self._session is not None and self._session.state != "idle":
            return
        self._refresh_soniox_status()

        use_soniox = self.engine_combo.get_active_id() == "soniox"
        if use_soniox and not resolve_soniox_api_key(
            getattr(self.speech_engine, "soniox_api_key", "")
        ):
            msg = (
                "Missing Soniox API key. Configure it in Settings → Speech Model "
                "or set SONIOX_API_KEY."
            )
            self.state_label.set_markup(
                f"<span foreground='#e5a50a'><b>Missing Soniox API key.</b></span> "
                "Configure it in Settings → Speech Model or set SONIOX_API_KEY."
            )
            self._overlay.set_sources(self._sources, self.source_combo.get_active_id() or "default")
            self._overlay.caption_label.set_markup(
                f"<span foreground='#e5a50a'>{html.escape(msg)}</span>"
            )
            if not self.get_visible():
                self._present_studio()
            return

        source_id = self.source_combo.get_active_id() or "default"
        src = self._get_source_by_id(source_id)
        output_dir = self.output_chooser.get_filename() or DEFAULT_OUTPUT_DIR
        self.transcript_buffer.set_text("")
        self._overlay.reset_transcript_panel()

        session = SubtitleRecordingSession(
            self.speech_engine,
            audio_source=src,
            record_screen=record_screen,
            output_dir=output_dir,
            container_format=self.format_combo.get_active_id() or "mkv",
            fps=int(self.config_manager.get("subtitle", "fps", 30)),
            embed_subtitles=embed_subtitles,
            save_transcript=save_transcript,
            use_soniox=use_soniox,
            language=self.lang_combo.get_active_id() or "auto",
            show_speaker_labels=self.speaker_check.get_active(),
            on_subtitle=lambda c, af, ai, sp: GLib.idle_add(
                self._on_subtitle_update, c, af, ai, sp
            ),
            on_level=lambda lvl: GLib.idle_add(self._on_level_update, lvl),
            on_state=lambda st, msg: GLib.idle_add(
                self._on_state_update, st, msg, record_screen, save_transcript
            ),
            on_elapsed=lambda secs: GLib.idle_add(self._on_elapsed_update, secs),
            on_source_changed=lambda new_src: GLib.idle_add(
                self._on_session_source_changed, new_src
            ),
        )
        self._session = session
        self._notify_session_active(True)
        self.start_btn.set_sensitive(False)
        self.mode_combo.set_sensitive(False)
        self.engine_combo.set_sensitive(False)
        self.lang_combo.set_sensitive(False)
        self.format_combo.set_sensitive(False)
        self.embed_subs_check.set_sensitive(False)
        self.save_transcript_check.set_sensitive(False)
        self.output_chooser.set_sensitive(False)

        self._overlay.stop_btn.set_tooltip_text(
            "Stop and save recording"
            if (record_screen or save_transcript)
            else "Stop live subtitles (nothing saved)"
        )
        if self.overlay_toggle.get_active():
            self._overlay.set_sources(self._sources, src.id)
            self._overlay.update_status(
                "preparing",
                recording_screen=record_screen,
                saving=(record_screen or save_transcript),
            )
            self._overlay.show_all()

        def _worker() -> None:
            ok, err = session.start()
            if not ok:
                GLib.idle_add(self._on_start_failed, err)

        threading.Thread(target=_worker, name="subtitle-start", daemon=True).start()

    def _on_start_failed(self, message: str) -> bool:
        self._session = None
        self._notify_session_active(False)
        self._overlay.hide()
        self._set_idle_controls()
        self.state_label.set_markup(
            f"<span foreground='#e5a50a'>{html.escape(message or 'Could not start session.')}</span>"
        )
        return False

    def _set_idle_controls(self) -> None:
        self.start_btn.set_sensitive(True)
        self.pause_btn.set_sensitive(False)
        self.pause_btn.set_label("Pause")
        self.stop_btn.set_sensitive(False)
        self.mode_combo.set_sensitive(True)
        self.engine_combo.set_sensitive(True)
        self.lang_combo.set_sensitive(True)
        self.save_transcript_check.set_sensitive(True)
        self.output_chooser.set_sensitive(True)
        self._update_mode_ui()

    def _on_pause_resume_clicked(self) -> None:
        if self._session is None:
            return
        if self._session.state == "running":
            self._session.pause()
            self.pause_btn.set_label("Resume")
        elif self._session.state == "paused":
            self._session.resume()
            self.pause_btn.set_label("Pause")

    def _on_stop_clicked(self) -> None:
        session = self._session
        if session is None:
            return
        self.stop_btn.set_sensitive(False)
        self.pause_btn.set_sensitive(False)

        def _stop_worker() -> None:
            result = session.stop()
            GLib.idle_add(self._on_session_finished, result)

        threading.Thread(target=_stop_worker, name="subtitle-stop", daemon=True).start()

    def _on_session_finished(self, result: SessionResult) -> bool:
        self._session = None
        self._notify_session_active(False)
        self._last_result = result
        self._overlay.hide()
        self._set_idle_controls()
        self.level_bar.set_value(0.0)

        saved_items: list[str] = []
        if result.video_path:
            saved_items.append(os.path.basename(result.video_path))
        if result.srt_path:
            saved_items.append(os.path.basename(result.srt_path))
        if saved_items:
            summary = (
                f"<b>Saved:</b> {html.escape(', '.join(saved_items))} ({result.cue_count} cues)"
            )
        else:
            summary = f"Stopped ({result.cue_count} cues — nothing saved)"
        if result.warnings:
            summary += f" — <span foreground='#e5a50a'>{html.escape(result.warnings[-1])}</span>"
        self.state_label.set_markup(summary)
        return False

    def _on_studio_mapped(self, *_args: Any) -> None:
        if self._studio_transcript_dirty:
            self._studio_transcript_dirty = False
            self._render_studio_transcript()

    def _render_studio_transcript(self) -> None:
        cues, active_final, active_interim, active_speaker = self._latest_transcript_state
        lines: list[str] = []
        show_sp = self.speaker_check.get_active()
        for cue in cues:
            stamp = format_timestamp_txt(cue.start_ms)
            sp = f"[Speaker {cue.speaker}] " if (show_sp and cue.speaker) else ""
            lines.append(f"[{stamp}] {sp}{cue.text.strip()}")
        live = (active_final + (" " + active_interim if active_interim else "")).strip()
        if live:
            sp = f"[Speaker {active_speaker}] " if (show_sp and active_speaker) else ""
            lines.append(f"[LIVE] {sp}{live}")
        self.transcript_buffer.set_text("\n".join(lines))
        end_iter = self.transcript_buffer.get_end_iter()
        mark = self.transcript_buffer.create_mark(None, end_iter, False)
        self.transcript_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        self.transcript_buffer.delete_mark(mark)

    def _on_subtitle_update(
        self,
        cues: list[SubtitleCue],
        active_final: str,
        active_interim: str,
        active_speaker: Optional[str],
    ) -> bool:
        self._overlay.update_subtitle(cues, active_final, active_interim, active_speaker)
        self._latest_transcript_state = (cues, active_final, active_interim, active_speaker)
        if not self.get_visible():
            self._studio_transcript_dirty = True
            return False
        self._studio_transcript_dirty = False
        self._render_studio_transcript()
        return False

    def _on_level_update(self, level: float) -> bool:
        self.level_bar.set_value(max(0.0, min(100.0, level)))
        self._overlay.update_level(level)
        return False

    def _on_elapsed_update(self, seconds: float) -> bool:
        self.elapsed_label.set_text(_format_elapsed(seconds))
        self._overlay.update_elapsed(seconds)
        return False

    def _on_state_update(
        self,
        state: str,
        message: str,
        record_screen: bool,
        save_transcript: bool = False,
    ) -> bool:
        self._overlay.update_status(
            state,
            recording_screen=record_screen,
            saving=(record_screen or save_transcript),
        )
        if state in ("running", "paused"):
            self.pause_btn.set_sensitive(True)
            self.stop_btn.set_sensitive(True)
            self.pause_btn.set_label("Resume" if state == "paused" else "Pause")
        label = message or state.capitalize()
        color = "#e01b24" if (state == "running" and record_screen) else "#26a269"
        if state in ("paused", "stopping"):
            color = "#e5a50a"
        elif state == "error":
            color = "#e01b24"
        self.state_label.set_markup(
            f"<span foreground='{color}' weight='bold'>{html.escape(state.upper())}</span> — "
            f"{html.escape(label)}"
        )
        return False

    def _on_session_source_changed(self, new_src: AudioSource) -> bool:
        self._syncing_source = True
        try:
            self.source_combo.set_active_id(new_src.id)
        finally:
            self._syncing_source = False
        self._overlay.set_active_source_id(new_src.id)
        return False

    def _on_save_transcript_clicked(self, _btn: Gtk.Button) -> None:
        cues = self._overlay._transcript_panel.get_export_cues()
        if not cues:
            self.state_label.set_text("Nothing to save yet.")
            return
        try:
            saved_path = _prompt_save_transcript(
                self, cues, include_speakers=self.speaker_check.get_active()
            )
            if saved_path:
                self.state_label.set_markup(
                    f"<b>Saved:</b> {html.escape(os.path.basename(saved_path))}"
                )
        except OSError as exc:
            logger.error("Failed to save transcript: %s", exc)
            self.state_label.set_text(f"Save failed: {exc}")

    def _on_copy_transcript(self, _btn: Gtk.Button) -> None:
        text = self.transcript_buffer.get_text(
            self.transcript_buffer.get_start_iter(),
            self.transcript_buffer.get_end_iter(),
            False,
        )
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()

    def _on_open_output_folder(self, _btn: Gtk.Button) -> None:
        folder = self.output_chooser.get_filename() or DEFAULT_OUTPUT_DIR
        os.makedirs(folder, exist_ok=True)
        try:
            subprocess.Popen(
                ["xdg-open", folder],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=host_env(),
            )
        except OSError as exc:
            logger.warning("Failed to open output folder %s: %s", folder, exc)

    def _on_delete_event(self, _widget: Gtk.Widget, _event: Gdk.Event) -> bool:
        # Keep the overlay alive if a recording/subtitle session is still running.
        if self._session is not None and self._session.state in ("preparing", "running", "paused"):
            self.hide()
            return True
        self._overlay.hide()
        return False

    def shutdown(self) -> None:
        """Stop any running session and destroy windows on application quit."""
        self._destroyed = True
        session = self._session
        self._session = None
        if session is not None and session.state != "idle":
            session.stop()
        try:
            self._overlay.destroy_all()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass
