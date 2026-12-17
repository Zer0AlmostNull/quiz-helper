"""Native Linux (KDE Plasma / Wayland & X11) system tray indicator using PySide6 + evdev."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QSystemTrayIcon,
)

from quiz_helper.cli.ask import ENV_PATH, copy_to_clipboard, load_env_file
from quiz_helper.config import (
    CLIPBOARD_ENTRY_PATH,
    discover_material_subfolders,
    discover_material_topics,
    get_effective_materials_dir,
    get_effective_topic,
    get_search_mode,
    is_auto_clipboard_enabled,
    load_state,
    update_state,
)
from quiz_helper.pipeline.index import (
    build_semantic_index,
    db_path_for_dir,
    get_index_status,
    sync_index,
)
from quiz_helper.ui.hotkeys_evdev import EvdevHotkeyListener

ANSWER_PATH = Path("/tmp/quiz_answer.txt")
TRIGGER_PATH = Path("/tmp/quiz_trigger")
LOG_PATH = Path("/tmp/quiz_helper.log")
PID_PATH = Path("/tmp/quiz_menubar.pid")

MAX_BADGE_LEN = 5
TOPIC_PRESETS: list[tuple[str, str]] = [
    ("Auto (dowolny)", ""),
]
SEARCH_MODE_OPTIONS: list[tuple[str, str]] = [
    ("fast", "fast (FTS5 — najszybszy)"),
    ("balanced", "balanced (FTS5 + fallback AI)"),
    ("best", "best (Hybryda FTS5 + AI)"),
]
BAR_STATUS_SYMBOLS = {
    "?": "-2",
    "…": "-1",
}

_FONT_CANDIDATES = (
    "/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def format_badge_text(answer: str) -> str:
    """Format answer into a compact badge string suitable for a 64x64 tray icon."""
    clean = " ".join(answer.split()) or "?"
    mapped = BAR_STATUS_SYMBOLS.get(clean, clean)
    if len(mapped) <= MAX_BADGE_LEN:
        return mapped
    return mapped[: MAX_BADGE_LEN - 1] + "…"


def _load_badge_font(pixel_size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=pixel_size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=pixel_size)
    except TypeError:
        return ImageFont.load_default()


def render_badge_image(answer: str, size: int = 64) -> Image.Image:
    """Render a subtle high-contrast tray badge image with the short answer text."""
    text = format_badge_text(answer)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_color = (30, 32, 38, 225)
    border_color = (255, 255, 255, 65)
    text_color = (245, 247, 250, 255)
    if text == "!":
        bg_color = (145, 38, 38, 235)
        border_color = (255, 160, 160, 120)
    elif text == "-1":
        text_color = (170, 205, 255, 255)

    margin = 2
    radius = max(10, size // 5)
    draw.rounded_rectangle(
        [margin, margin, size - margin - 1, size - margin - 1],
        radius=radius,
        fill=bg_color,
        outline=border_color,
        width=2,
    )

    font_size = 34 if len(text) <= 2 else (24 if len(text) == 3 else 18)
    font = _load_badge_font(font_size)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = (size - tw) / 2 - bbox[0]
    y = (size - th) / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill=text_color)
    return img


def render_badge_icon(answer: str) -> QIcon:
    """Convert a rendered Pillow badge image into a Qt QIcon."""
    img = render_badge_image(answer, size=64)
    raw = img.tobytes("raw", "RGBA")
    qimg = QImage(raw, img.width, img.height, img.width * 4, QImage.Format.Format_RGBA8888)
    return QIcon(QPixmap.fromImage(qimg.copy()))


class QuizTrayApp(QObject):
    """PySide6 system tray indicator with evdev global hotkeys for Fedora KDE Plasma."""

    _materials_status_signal = Signal(str)

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        load_env_file(ENV_PATH)

        self.last_value: str | None = None
        self.last_topic: str | None = None
        self.last_materials_dir: str | None = None
        self.last_search_mode: str | None = None
        self.last_auto_copy: bool | None = None
        self._last_topic_menu_sig: tuple[str, tuple[str, ...]] | None = None
        self._last_folders_menu_sig: tuple[str, tuple[str, ...]] | None = None
        self._poll_count: int = 0
        self.full_answer: str = "?"
        self.full_clipboard_entry: str = "?"
        self._visible: bool = True
        self._index_lock = threading.Lock()
        self._status_checking = False

        self.tray = QSystemTrayIcon(render_badge_icon("?"), self)
        self.tray.setToolTip("Quiz Helper: ?")

        self.menu = QMenu()
        self.full_answer_action = QAction("Odp: ?", self.menu)
        self.full_answer_action.triggered.connect(self.show_full_answer)
        self.menu.addAction(self.full_answer_action)

        self.auto_copy_action = QAction("Kopiuj do schowka automatycznie", self.menu, checkable=True)
        self.auto_copy_action.triggered.connect(self.toggle_auto_copy)
        self.menu.addAction(self.auto_copy_action)
        self.menu.addSeparator()

        self.check_action = QAction("Sprawdź teraz", self.menu)
        self.check_action.triggered.connect(self.check_now)
        self.menu.addAction(self.check_action)

        # Topic submenu (dynamically populated with detected folders + recent topics)
        self.topic_menu = QMenu("Temat: Auto (dowolny)", self.menu)
        self.topic_group = QActionGroup(self.topic_menu)
        self.topic_group.setExclusive(True)
        self.preset_actions: dict[str, QAction] = {}
        self.custom_topic_action = QAction("Własny temat...", self.topic_menu, checkable=True)
        self._rebuild_topic_menu()
        self.menu.addMenu(self.topic_menu)

        # Materials submenu
        self.materials_menu = QMenu("Materiały: Brak", self.menu)
        self.materials_status_action = QAction("Brak wybranego folderu", self.materials_menu)
        self.materials_status_action.setEnabled(False)
        self.materials_menu.addAction(self.materials_status_action)
        self.materials_menu.addSeparator()

        self.folders_menu = QMenu("Wykryte / ostatnie foldery", self.materials_menu)
        self._rebuild_materials_folders_menu()
        self.materials_menu.addMenu(self.folders_menu)

        self.search_mode_menu = QMenu("Tryb szukania: fast", self.materials_menu)
        self.search_mode_group = QActionGroup(self.search_mode_menu)
        self.search_mode_group.setExclusive(True)
        self.search_mode_actions: dict[str, QAction] = {}
        for mode_key, mode_label in SEARCH_MODE_OPTIONS:
            act = QAction(mode_label, self.search_mode_menu, checkable=True)
            act.triggered.connect(lambda _checked=False, m=mode_key: self.set_search_mode(m))
            self.search_mode_group.addAction(act)
            self.search_mode_menu.addAction(act)
            self.search_mode_actions[mode_key] = act
        self.materials_menu.addMenu(self.search_mode_menu)
        self.materials_menu.addSeparator()

        choose_dir_act = QAction("Wybierz folder...", self.materials_menu)
        choose_dir_act.triggered.connect(self.choose_materials_dir)
        self.materials_menu.addAction(choose_dir_act)

        prep_act = QAction("Przygotuj materiały", self.materials_menu)
        prep_act.triggered.connect(self.prepare_materials)
        self.materials_menu.addAction(prep_act)

        rebuild_act = QAction("Przebuduj od zera", self.materials_menu)
        rebuild_act.triggered.connect(self.reindex_materials)
        self.materials_menu.addAction(rebuild_act)

        clear_dir_act = QAction("Wyczyść materiały", self.materials_menu)
        clear_dir_act.triggered.connect(self.clear_materials_dir)
        self.materials_menu.addAction(clear_dir_act)
        self.menu.addMenu(self.materials_menu)

        clear_ans_act = QAction("Wyczyść", self.menu)
        clear_ans_act.triggered.connect(self.clear_answer)
        self.menu.addAction(clear_ans_act)

        err_act = QAction("Ostatni błąd", self.menu)
        err_act.triggered.connect(self.show_last_error)
        self.menu.addAction(err_act)

        self.menu.addSeparator()
        quit_act = QAction("Wyjdź", self.menu)
        quit_act.triggered.connect(self.quit_app)
        self.menu.addAction(quit_act)

        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_tray_activated)
        self._materials_status_signal.connect(self.materials_status_action.setText)

        self.sync_topic_checkmarks()
        self.sync_search_mode_checkmarks()
        self.sync_auto_copy_checkmark()
        self.sync_materials_label()
        self.tray.show()

        self.check_spec = os.environ.get("HOTKEY_CHECK", "ctrl+alt+q").strip()
        self.toggle_spec = os.environ.get("HOTKEY_TOGGLE", "ctrl+alt+h").strip()
        self.hotkeys = EvdevHotkeyListener(self.check_spec, self.toggle_spec, log_path=LOG_PATH)
        self.hotkeys.check_triggered.connect(self._on_hotkey_check)
        self.hotkeys.toggle_triggered.connect(self.toggle_visibility)
        self.hotkeys.start()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_state)
        self.timer.start(200)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_full_answer()

    def _on_hotkey_check(self) -> None:
        if self._visible:
            self.check_now()

    def toggle_visibility(self) -> None:
        self._visible = not self._visible
        self.tray.setVisible(self._visible)

    def _current_materials_dir(self) -> str:
        return get_effective_materials_dir()

    def _rebuild_topic_menu(self) -> None:
        raw_dir = self._current_materials_dir()
        mat_dir = Path(raw_dir).expanduser() if raw_dir else None
        state = load_state()
        sig = (raw_dir, tuple(state.recent_topics))
        if sig == self._last_topic_menu_sig:
            return
        self._last_topic_menu_sig = sig

        self.topic_menu.clear()
        for act in list(self.topic_group.actions()):
            self.topic_group.removeAction(act)
        self.preset_actions.clear()

        auto_act = QAction("Auto (dowolny)", self.topic_menu, checkable=True)
        auto_act.triggered.connect(lambda _checked=False: self.set_topic("Auto (dowolny)", ""))
        self.topic_group.addAction(auto_act)
        self.topic_menu.addAction(auto_act)
        self.preset_actions[""] = auto_act

        detected = discover_material_topics(mat_dir, state.recent_topics)
        self.topic_menu.addSeparator()
        if detected:
            for topic_name in detected:
                act = QAction(topic_name, self.topic_menu, checkable=True)
                act.triggered.connect(
                    lambda _checked=False, name=topic_name: self.set_topic(name, name)
                )
                self.topic_group.addAction(act)
                self.topic_menu.addAction(act)
                self.preset_actions[topic_name] = act
        else:
            empty_act = QAction("(Wybierz folder materiałów, aby wykryć tematy)", self.topic_menu)
            empty_act.setEnabled(False)
            self.topic_menu.addAction(empty_act)

        self.topic_menu.addSeparator()
        self.custom_topic_action = QAction("Własny temat...", self.topic_menu, checkable=True)
        self.custom_topic_action.triggered.connect(self.set_custom_topic)
        self.topic_group.addAction(self.custom_topic_action)
        self.topic_menu.addAction(self.custom_topic_action)
        self.last_topic = None

    def _rebuild_materials_folders_menu(self) -> None:
        raw_dir = self._current_materials_dir()
        mat_dir = Path(raw_dir).expanduser() if raw_dir else None
        state = load_state()
        sig = (raw_dir, tuple(state.recent_materials_dirs))
        if sig == self._last_folders_menu_sig:
            return
        self._last_folders_menu_sig = sig

        self.folders_menu.clear()
        subfolders = discover_material_subfolders(mat_dir)
        added = 0

        if subfolders:
            header = QAction("Podfoldery aktywnego katalogu:", self.folders_menu)
            header.setEnabled(False)
            self.folders_menu.addAction(header)
            for sub in subfolders:
                act = QAction(f"📁 {sub.name}", self.folders_menu)
                act.triggered.connect(lambda _checked=False, p=str(sub): self._select_materials_dir(p))
                self.folders_menu.addAction(act)
                added += 1

        recent_valid = [
            p for p in state.recent_materials_dirs if Path(p).expanduser().is_dir() and p != raw_dir
        ]
        if recent_valid:
            if added:
                self.folders_menu.addSeparator()
            header = QAction("Ostatnio używane:", self.folders_menu)
            header.setEnabled(False)
            self.folders_menu.addAction(header)
            for recent in recent_valid:
                name = Path(recent).name or recent
                act = QAction(f"🕘 {name}", self.folders_menu)
                act.setToolTip(recent)
                act.triggered.connect(lambda _checked=False, p=recent: self._select_materials_dir(p))
                self.folders_menu.addAction(act)
                added += 1

        if not added:
            none_act = QAction("(Brak wykrytych folderów)", self.folders_menu)
            none_act.setEnabled(False)
            self.folders_menu.addAction(none_act)

    def sync_topic_checkmarks(self) -> None:
        self._rebuild_topic_menu()
        current = get_effective_topic()
        if current == self.last_topic:
            return
        self.last_topic = current

        if current in self.preset_actions:
            self.preset_actions[current].setChecked(True)
            label = "Auto (dowolny)" if not current else current
            short = label[:24] + ("…" if len(label) > 24 else "")
            self.topic_menu.setTitle(f"Temat: {short}")
        else:
            self.custom_topic_action.setChecked(True)
            short = current[:24] + ("…" if len(current) > 24 else "")
            self.topic_menu.setTitle(f"Temat: {short}")

    def sync_search_mode_checkmarks(self) -> None:
        current = get_search_mode()
        if current == self.last_search_mode:
            return
        self.last_search_mode = current
        if current in self.search_mode_actions:
            self.search_mode_actions[current].setChecked(True)
        self.search_mode_menu.setTitle(f"Tryb szukania: {current}")

    def sync_auto_copy_checkmark(self) -> None:
        enabled = is_auto_clipboard_enabled()
        if enabled == self.last_auto_copy:
            return
        self.last_auto_copy = enabled
        self.auto_copy_action.setChecked(enabled)

    def toggle_auto_copy(self, checked: bool) -> None:
        update_state(clipboard_auto_copy=checked)
        os.environ["CLIPBOARD_AUTO_COPY"] = "true" if checked else "false"
        self.sync_auto_copy_checkmark()

    def set_search_mode(self, mode: str) -> None:
        update_state(search_mode=mode)
        os.environ["QUIZ_SEARCH_MODE"] = mode
        self.sync_search_mode_checkmarks()

        if mode in ("balanced", "best"):
            folder_str = self._current_materials_dir()
            if folder_str:
                folder = Path(folder_str).expanduser()
                if folder.is_dir():
                    db_path = db_path_for_dir(folder.resolve())
                    if db_path.exists():
                        self._warm_semantic_in_background(db_path, folder)

    def _warm_semantic_in_background(self, db_path: Path, folder: Path) -> None:
        if not self._index_lock.acquire(blocking=False):
            return
        self._materials_status_signal.emit("Przygotowuję wektory AI…")

        def worker() -> None:
            try:
                vecs = build_semantic_index(db_path)
                stats = get_index_status(folder)
                if vecs is None:
                    self._materials_status_signal.emit("Brak fastembed — używam fast")
                elif stats is not None:
                    self._materials_status_signal.emit(
                        f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                    )
                else:
                    self._materials_status_signal.emit("Wektory AI gotowe")
            except Exception as exc:
                self._materials_status_signal.emit(f"Błąd wektorów: {exc}")
            finally:
                self._index_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_materials_status(self, folder_str: str) -> None:
        if not folder_str:
            self._materials_status_signal.emit("Brak wybranego folderu")
            return
        folder = Path(folder_str).expanduser()
        if not folder.is_dir():
            self._materials_status_signal.emit("Folder nie istnieje")
            return
        if self._status_checking:
            return
        self._status_checking = True

        def check_worker() -> None:
            try:
                stats = get_index_status(folder)
                if stats is None:
                    self._materials_status_signal.emit("Nieprzygotowane (kliknij Przygotuj)")
                else:
                    self._materials_status_signal.emit(
                        f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                    )
            finally:
                self._status_checking = False

        threading.Thread(target=check_worker, daemon=True).start()

    def sync_materials_label(self) -> None:
        self._rebuild_materials_folders_menu()
        current = self._current_materials_dir()
        if current != self.last_materials_dir:
            self.last_materials_dir = current
            if not current:
                self.materials_menu.setTitle("Materiały: Brak")
            else:
                folder_name = Path(current).name or current
                short = folder_name[:22] + ("…" if len(folder_name) > 22 else "")
                self.materials_menu.setTitle(f"Materiały: {short}")
            if not self._index_lock.locked():
                self._refresh_materials_status(current)
        elif current and not self._index_lock.locked() and (self._poll_count % 150 == 0):
            self._refresh_materials_status(current)

    def _index_in_background(self, folder: Path, force_rebuild: bool = False) -> None:
        if not self._index_lock.acquire(blocking=False):
            return
        self._materials_status_signal.emit("Przygotowuję materiały…")

        def worker() -> None:
            try:
                build_vecs = get_search_mode() in ("balanced", "best")
                _, stats = sync_index(folder, force_rebuild=force_rebuild, build_vectors=build_vecs)
                self._materials_status_signal.emit(
                    f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                )
            except Exception as exc:
                self._materials_status_signal.emit(f"Błąd indeksu: {exc}")
            finally:
                self._index_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _select_materials_dir(self, folder_path: str) -> None:
        clean = folder_path.rstrip("/")
        update_state(materials_dir=clean, recent_materials_dir=clean)
        self.last_materials_dir = None
        self.sync_materials_label()
        self.sync_topic_checkmarks()

    def choose_materials_dir(self) -> None:
        start_dir = self._current_materials_dir() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(
            None,
            "Wybierz folder z materiałami (PDF, PPTX, DOC, DOCX, MD, TXT)",
            start_dir,
        )
        if chosen:
            self._select_materials_dir(chosen)

    def prepare_materials(self) -> None:
        current = self._current_materials_dir()
        if current:
            self._index_in_background(Path(current), force_rebuild=False)

    def reindex_materials(self) -> None:
        current = self._current_materials_dir()
        if current:
            self._index_in_background(Path(current), force_rebuild=True)

    def clear_materials_dir(self) -> None:
        update_state(materials_dir="")
        self._materials_status_signal.emit("Brak wybranego folderu")
        self.last_materials_dir = None
        self.sync_materials_label()
        self.sync_topic_checkmarks()

    def set_topic(self, _label: str, value: str) -> None:
        update_state(topic=value)
        self.sync_topic_checkmarks()

    def set_custom_topic(self) -> None:
        current = get_effective_topic()
        text, ok = QInputDialog.getText(
            None,
            "Własny kontekst / przedmiot",
            "Podaj krótki opis tematu (zostaw puste dla trybu Auto):",
            text=current,
        )
        if ok:
            clean = text.strip()
            update_state(topic=clean, recent_topic=clean or None)
            self.sync_topic_checkmarks()
        else:
            self.last_topic = None
            self.sync_topic_checkmarks()

    def poll_state(self) -> None:
        self._poll_count += 1
        if TRIGGER_PATH.exists():
            TRIGGER_PATH.unlink(missing_ok=True)
            self.check_now()
        self.sync_topic_checkmarks()
        self.sync_search_mode_checkmarks()
        self.sync_auto_copy_checkmark()
        self.sync_materials_label()
        if not ANSWER_PATH.exists():
            return
        value = ANSWER_PATH.read_text(encoding="utf-8").strip() or "?"
        if value != self.last_value:
            self.last_value = value
            self.full_answer = value
            entry = ""
            if value not in ("?", "…", "!") and CLIPBOARD_ENTRY_PATH.exists():
                entry = CLIPBOARD_ENTRY_PATH.read_text(encoding="utf-8").strip()
            self.full_clipboard_entry = entry or value
            self.tray.setIcon(render_badge_icon(value))
            preview_source = self.full_clipboard_entry
            preview = preview_source if len(preview_source) <= 60 else preview_source[:59] + "…"
            self.tray.setToolTip(f"Quiz Helper: {preview}")
            self.full_answer_action.setText(f"Odp: {preview}")

    def check_now(self) -> None:
        subprocess.Popen([sys.executable, "-m", "quiz_helper.cli.ask"])

    def clear_answer(self) -> None:
        check_pid = Path("/tmp/quiz_check.pid")
        if check_pid.exists():
            try:
                pgid = int(check_pid.read_text(encoding="utf-8").strip())
                if pgid > 0:
                    os.killpg(pgid, signal.SIGKILL)
            except (ValueError, ProcessLookupError, PermissionError):
                pass
            finally:
                check_pid.unlink(missing_ok=True)
        CLIPBOARD_ENTRY_PATH.write_text("", encoding="utf-8")
        ANSWER_PATH.write_text("?", encoding="utf-8")

    def show_last_error(self) -> None:
        msg = (
            LOG_PATH.read_text(encoding="utf-8").strip() or "Brak błędów."
            if LOG_PATH.exists()
            else "Brak błędów."
        )
        QMessageBox.information(None, "Quiz Helper — log", msg)

    def _copy_to_clipboard(self, text: str) -> None:
        clipboard = self.app.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        copy_to_clipboard(text)

    def show_full_answer(self) -> None:
        text = self.full_clipboard_entry or self.full_answer
        self._copy_to_clipboard(text)
        QMessageBox.information(None, "Pełna odpowiedź", f"{text}\n\n(Skopiowano do schowka)")

    def quit_app(self) -> None:
        self.hotkeys.stop()
        self.tray.hide()
        self.app.quit()


def main() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    try:
        _tray = QuizTrayApp(app)
        sys.exit(app.exec())
    finally:
        PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
