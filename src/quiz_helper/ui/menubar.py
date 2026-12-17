"""Simple macOS menu bar indicator with native global hotkeys (no Shortcuts banner)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

if sys.platform != "darwin":
    _BaseApp = object
    _rumps_timer = lambda _interval: (lambda fn: fn)  # noqa: E731
else:
    import AppKit
    import Quartz
    import rumps

    _BaseApp = rumps.App
    _rumps_timer = rumps.timer

from quiz_helper.cli.ask import ENV_PATH, load_env_file
from quiz_helper.config import SEARCH_MODE_PATH, get_search_mode
from quiz_helper.pipeline.index import (
    build_semantic_index,
    db_path_for_dir,
    get_index_status,
    sync_index,
)

ANSWER_PATH = Path("/tmp/quiz_answer.txt")
TOPIC_PATH = Path("/tmp/quiz_topic.txt")
MATERIALS_DIR_PATH = Path("/tmp/quiz_materials_dir.txt")
TRIGGER_PATH = Path("/tmp/quiz_trigger")
LOG_PATH = Path("/tmp/quiz_helper.log")
PID_PATH = Path("/tmp/quiz_menubar.pid")

MAX_TITLE_LEN = 12
TOPIC_PRESETS: list[tuple[str, str]] = [
    ("Auto (dowolny)", ""),
]
SEARCH_MODE_OPTIONS: list[tuple[str, str]] = [
    ("fast", "fast (FTS5 — najszybszy)"),
    ("balanced", "balanced (FTS5 + fallback AI)"),
    ("best", "best (Hybryda FTS5 + AI)"),
]

if sys.platform == "darwin":
    MODIFIER_MASK = (
        Quartz.kCGEventFlagMaskCommand
        | Quartz.kCGEventFlagMaskAlternate
        | Quartz.kCGEventFlagMaskControl
        | Quartz.kCGEventFlagMaskShift
    )

    KEY_ALIASES: dict[str, tuple[set[str], set[int]]] = {
        "§": ({"§", "±"}, {10}),
        "section": ({"§", "±"}, {10}),
        "`": ({"`", "~"}, {50}),
        "1": ({"1"}, {18}),
        "2": ({"2"}, {19}),
        "3": ({"3"}, {20}),
        "4": ({"4"}, {21}),
        "7": ({"7"}, {26}),
        "f7": (set(), {98}),
        "f8": (set(), {100}),
        "f9": (set(), {101}),
    }

    FLAG_MAP = {
        "cmd": Quartz.kCGEventFlagMaskCommand,
        "command": Quartz.kCGEventFlagMaskCommand,
        "opt": Quartz.kCGEventFlagMaskAlternate,
        "option": Quartz.kCGEventFlagMaskAlternate,
        "alt": Quartz.kCGEventFlagMaskAlternate,
        "ctrl": Quartz.kCGEventFlagMaskControl,
        "control": Quartz.kCGEventFlagMaskControl,
        "shift": Quartz.kCGEventFlagMaskShift,
    }


def parse_hotkey(spec: str) -> tuple[int, set[str], set[int]]:
    """Parse hotkey spec like 'cmd+§' or 'ctrl+1' into (flags, chars, keycodes)."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return 0, set(), set()
    flags = 0
    for mod in parts[:-1]:
        flags |= FLAG_MAP.get(mod, 0)
    key = parts[-1]
    if key in KEY_ALIASES:
        chars, codes = KEY_ALIASES[key]
        return flags, set(chars), set(codes)
    return flags, {key}, set()


def cgevent_matches_hotkey(event, parsed: tuple[int, set[str], set[int]]) -> bool:
    """Return True if a Quartz CGEventRef keyDown matches the parsed hotkey."""
    req_flags, chars, codes = parsed
    if not chars and not codes:
        return False
    ev_flags = int(Quartz.CGEventGetFlags(event)) & int(MODIFIER_MASK)
    if ev_flags != req_flags:
        return False
    ev_code = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
    if ev_code in codes:
        return True
    try:
        ns_ev = AppKit.NSEvent.eventWithCGEvent_(event)
        ev_char = (ns_ev.charactersIgnoringModifiers() or "").lower() if ns_ev is not None else ""
    except Exception:
        ev_char = ""
    return ev_char in chars


BAR_STATUS_SYMBOLS = {
    "?": "-2",
    "…": "-1",
}


def format_bar_title(answer: str) -> str:
    """Keep menu bar title short, map status symbols, and always end with '°C'."""
    clean = " ".join(answer.split()) or "?"
    mapped = BAR_STATUS_SYMBOLS.get(clean, clean)
    formatted = mapped if mapped.endswith("°C") else f"{mapped}°C"
    if len(formatted) <= MAX_TITLE_LEN:
        return formatted
    return formatted[: MAX_TITLE_LEN - 2] + "…°C"


class QuizMenuBarApp(_BaseApp):
    """Menu bar app showing the latest answer written by ask_gemini.py."""

    def __init__(self) -> None:
        super().__init__(format_bar_title("?"))
        load_env_file(ENV_PATH)

        self.last_value: str | None = None
        self.last_topic: str | None = None
        self.last_materials_dir: str | None = None
        self.last_search_mode: str | None = None
        self.materials_status_text: str | None = None
        self._poll_count: int = 0
        self.full_answer: str = "?"
        self._visible: bool = True
        self._icon_applied: bool = False
        self._dialog_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._event_tap = None
        self._runloop_source = None
        self._tap_callback = None

        self.check_spec = os.environ.get("HOTKEY_CHECK", "cmd+§").strip()
        self.toggle_spec = os.environ.get("HOTKEY_TOGGLE", "ctrl+§").strip()
        self.check_hotkey = parse_hotkey(self.check_spec)
        self.toggle_hotkey = parse_hotkey(self.toggle_spec)

        self.full_answer_item = rumps.MenuItem(
            "Odp: ?", callback=self.show_full_answer
        )
        self.topic_menu = rumps.MenuItem("Temat: Auto (dowolny)")
        self.preset_items: dict[str, rumps.MenuItem] = {}

        for label, value in TOPIC_PRESETS:
            item = rumps.MenuItem(
                label,
                callback=lambda sender, lbl=label, val=value: self.set_topic(lbl, val),
            )
            self.preset_items[label] = item
            self.topic_menu.add(item)

        self.custom_topic_item = rumps.MenuItem("Własny temat...", callback=self.set_custom_topic)
        self.topic_menu.add(rumps.separator)
        self.topic_menu.add(self.custom_topic_item)

        self.search_mode_menu = rumps.MenuItem("Tryb szukania: fast")
        self.search_mode_items: dict[str, rumps.MenuItem] = {}
        for mode_key, mode_label in SEARCH_MODE_OPTIONS:
            item = rumps.MenuItem(
                mode_label,
                callback=lambda sender, m=mode_key: self.set_search_mode(m),
            )
            self.search_mode_items[mode_key] = item
            self.search_mode_menu.add(item)

        self.materials_menu = rumps.MenuItem("Materiały: Brak")
        self.materials_status_item = rumps.MenuItem("Brak wybranego folderu")
        self.materials_menu.add(self.materials_status_item)
        self.materials_menu.add(rumps.separator)
        self.materials_menu.add(self.search_mode_menu)
        self.materials_menu.add(rumps.separator)
        self.materials_menu.add(rumps.MenuItem("Wybierz folder...", callback=self.choose_materials_dir))
        self.materials_menu.add(rumps.MenuItem("Przygotuj materiały", callback=self.prepare_materials))
        self.materials_menu.add(rumps.MenuItem("Przebuduj od zera", callback=self.reindex_materials))
        self.materials_menu.add(rumps.MenuItem("Wyczyść materiały", callback=self.clear_materials_dir))

        self.sync_topic_checkmarks()
        self.sync_search_mode_checkmarks()
        self.sync_materials_label()

        self.menu = [
            self.full_answer_item,
            rumps.separator,
            rumps.MenuItem("Sprawdź teraz", callback=self.check_now),
            self.topic_menu,
            self.materials_menu,
            rumps.MenuItem("Wyczyść", callback=self.clear_answer),
            rumps.MenuItem("Ostatni błąd", callback=self.show_last_error),
        ]

        self._setup_hotkeys()

    def _setup_hotkeys(self) -> None:
        has_access = bool(Quartz.CGPreflightListenEventAccess())
        if not has_access:
            Quartz.CGRequestListenEventAccess()
            has_access = bool(Quartz.CGPreflightListenEventAccess())

        if has_access:
            self._attach_event_tap()

    def _attach_event_tap(self) -> None:
        if self._event_tap is not None:
            return

        def tap_callback(proxy, event_type, event, refcon):
            if event_type in (
                Quartz.kCGEventTapDisabledByTimeout,
                Quartz.kCGEventTapDisabledByUserInput,
            ):
                if self._event_tap is not None:
                    Quartz.CGEventTapEnable(self._event_tap, True)
                return event

            if event_type != Quartz.kCGEventKeyDown:
                return event

            autorepeat = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventAutorepeat
            )
            if autorepeat:
                return event

            if cgevent_matches_hotkey(event, self.toggle_hotkey):
                self.toggle_visibility(None)
            elif self._visible and cgevent_matches_hotkey(event, self.check_hotkey):
                self.check_now(None)

            return event

        tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown),
            tap_callback,
            None,
        )
        if tap is None:
            return

        source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetMain(), source, Quartz.kCFRunLoopCommonModes
        )
        Quartz.CGEventTapEnable(tap, True)
        self._tap_callback = tap_callback
        self._event_tap = tap
        self._runloop_source = source

    def _ensure_bar_icon(self) -> None:
        if self._icon_applied:
            return
        status_item = getattr(self._nsapp, "nsstatusitem", None)
        if status_item is None:
            return
        img = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            "cloud.fill", None
        )
        if img is not None:
            cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
                15.0, AppKit.NSFontWeightRegular
            )
            sized = img.imageWithSymbolConfiguration_(cfg) or img
            sized.setTemplate_(True)
            status_item.setImage_(sized)
            button = status_item.button()
            if button is not None:
                button.setImagePosition_(AppKit.NSImageLeft)
        self._icon_applied = True

    def toggle_visibility(self, _) -> None:
        self._visible = not self._visible
        status_item = getattr(self._nsapp, "nsstatusitem", None)
        if status_item is not None:
            status_item.setVisible_(self._visible)

    def _current_materials_dir(self) -> str:
        if MATERIALS_DIR_PATH.exists():
            return MATERIALS_DIR_PATH.read_text(encoding="utf-8").strip()
        return os.environ.get("MATERIALS_DIR", "").strip()

    def sync_topic_checkmarks(self) -> None:
        current = TOPIC_PATH.read_text(encoding="utf-8").strip() if TOPIC_PATH.exists() else ""
        if current == self.last_topic:
            return
        self.last_topic = current

        matched_label = None
        for label, value in TOPIC_PRESETS:
            is_active = value == current
            self.preset_items[label].state = 1 if is_active else 0
            if is_active:
                matched_label = label

        if matched_label:
            self.custom_topic_item.state = 0
            self.topic_menu.title = f"Temat: {matched_label}"
        else:
            self.custom_topic_item.state = 1
            short = current[:24] + ("…" if len(current) > 24 else "")
            self.topic_menu.title = f"Temat: {short}"

    def sync_search_mode_checkmarks(self) -> None:
        current = get_search_mode()
        if current == self.last_search_mode:
            return
        self.last_search_mode = current
        for mode_key, item in self.search_mode_items.items():
            item.state = 1 if mode_key == current else 0
        self.search_mode_menu.title = f"Tryb szukania: {current}"

    def set_search_mode(self, mode: str) -> None:
        SEARCH_MODE_PATH.write_text(mode, encoding="utf-8")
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
        self.materials_status_text = "Przygotowuję wektory AI…"

        def worker() -> None:
            try:
                vecs = build_semantic_index(db_path)
                stats = get_index_status(folder)
                if vecs is None:
                    self.materials_status_text = "Brak fastembed — używam fast"
                elif stats is not None:
                    self.materials_status_text = (
                        f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                    )
                else:
                    self.materials_status_text = "Wektory AI gotowe"
            except Exception as exc:
                self.materials_status_text = f"Błąd wektorów: {exc}"
            finally:
                self._index_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_materials_status(self, folder_str: str) -> None:
        if not folder_str:
            self.materials_status_text = "Brak wybranego folderu"
            return
        folder = Path(folder_str).expanduser()
        if not folder.is_dir():
            self.materials_status_text = "Folder nie istnieje"
            return
        if getattr(self, "_status_checking", False):
            return
        self._status_checking = True

        def check_worker() -> None:
            try:
                stats = get_index_status(folder)
                if stats is None:
                    self.materials_status_text = "Nieprzygotowane (kliknij Przygotuj)"
                else:
                    self.materials_status_text = (
                        f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                    )
            finally:
                self._status_checking = False

        threading.Thread(target=check_worker, daemon=True).start()

    def sync_materials_label(self) -> None:
        current = self._current_materials_dir()
        if current != self.last_materials_dir:
            self.last_materials_dir = current
            if not current:
                self.materials_menu.title = "Materiały: Brak"
            else:
                folder_name = Path(current).name or current
                short = folder_name[:22] + ("…" if len(folder_name) > 22 else "")
                self.materials_menu.title = f"Materiały: {short}"
            if not self._index_lock.locked():
                self._refresh_materials_status(current)
        elif current and not self._index_lock.locked() and (self._poll_count % 150 == 0):
            self._refresh_materials_status(current)

        if self.materials_status_text is not None:
            self.materials_status_item.title = self.materials_status_text

    def _index_in_background(self, folder: Path, force_rebuild: bool = False) -> None:
        if not self._index_lock.acquire(blocking=False):
            return
        self.materials_status_text = "Przygotowuję materiały…"

        def worker() -> None:
            try:
                from quiz_helper.config import get_search_mode

                build_vecs = get_search_mode() in ("balanced", "best")
                _, stats = sync_index(folder, force_rebuild=force_rebuild, build_vectors=build_vecs)
                self.materials_status_text = (
                    f"Gotowe: {stats.total_files} plików | {stats.total_chunks} fragm."
                )
            except Exception as exc:
                self.materials_status_text = f"Błąd indeksu: {exc}"
            finally:
                self._index_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def choose_materials_dir(self, _) -> None:
        if not self._dialog_lock.acquire(blocking=False):
            return

        def picker_worker() -> None:
            try:
                proc = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "activate",
                        "-e",
                        'POSIX path of (choose folder with prompt "Wybierz folder z materiałami (PDF, PPTX, DOC, DOCX, MD, TXT):")',
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    chosen = proc.stdout.strip().rstrip("/")
                    if chosen:
                        MATERIALS_DIR_PATH.write_text(chosen, encoding="utf-8")
                        self.last_materials_dir = None
            finally:
                self._dialog_lock.release()

        threading.Thread(target=picker_worker, daemon=True).start()

    def prepare_materials(self, _) -> None:
        current = self._current_materials_dir()
        if not current:
            return
        self._index_in_background(Path(current), force_rebuild=False)

    def reindex_materials(self, _) -> None:
        current = self._current_materials_dir()
        if not current:
            return
        self._index_in_background(Path(current), force_rebuild=True)

    def clear_materials_dir(self, _) -> None:
        MATERIALS_DIR_PATH.write_text("", encoding="utf-8")
        self.materials_status_text = None
        self.last_materials_dir = None
        self.sync_materials_label()

    def set_topic(self, label: str, value: str) -> None:
        TOPIC_PATH.write_text(value, encoding="utf-8")
        self.sync_topic_checkmarks()

    def set_custom_topic(self, _) -> None:
        if not self._dialog_lock.acquire(blocking=False):
            return

        current = TOPIC_PATH.read_text(encoding="utf-8").strip() if TOPIC_PATH.exists() else ""

        def prompt_worker() -> None:
            try:
                proc = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "on run argv",
                        "-e",
                        "activate",
                        "-e",
                        'set res to display dialog (item 1 of argv) default answer (item 2 of argv) with title (item 3 of argv) buttons {"Anuluj", "Zapisz"} default button "Zapisz"',
                        "-e",
                        "return text returned of res",
                        "-e",
                        "end run",
                        "Podaj krótki opis tematu (zostaw puste dla trybu Auto):",
                        current,
                        "Własny kontekst / przedmiot",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    TOPIC_PATH.write_text(proc.stdout.strip(), encoding="utf-8")
            finally:
                self._dialog_lock.release()

        threading.Thread(target=prompt_worker, daemon=True).start()

    @_rumps_timer(0.2)
    def poll_state(self, _) -> None:
        self._poll_count += 1
        self._ensure_bar_icon()
        if self._poll_count % 10 == 0 and self._event_tap is None:
            if Quartz.CGPreflightListenEventAccess():
                self._attach_event_tap()
        if TRIGGER_PATH.exists():
            TRIGGER_PATH.unlink(missing_ok=True)
            self.check_now(None)
        self.sync_topic_checkmarks()
        self.sync_search_mode_checkmarks()
        self.sync_materials_label()
        if not ANSWER_PATH.exists():
            return
        value = ANSWER_PATH.read_text(encoding="utf-8").strip() or "?"
        if value != self.last_value:
            self.last_value = value
            self.full_answer = value
            self.title = format_bar_title(value)
            preview = value if len(value) <= 45 else value[:44] + "…"
            self.full_answer_item.title = f"Odp: {preview}"

    def check_now(self, _) -> None:
        subprocess.Popen([sys.executable, "-m", "quiz_helper.cli.ask"])

    def clear_answer(self, _) -> None:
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
        ANSWER_PATH.write_text("?", encoding="utf-8")

    def show_last_error(self, _) -> None:
        if LOG_PATH.exists():
            msg = LOG_PATH.read_text(encoding="utf-8").strip() or "Brak błędów."
        else:
            msg = "Brak błędów."

        def alert_worker() -> None:
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    "on run argv",
                    "-e",
                    "activate",
                    "-e",
                    'display dialog (item 1 of argv) with title (item 2 of argv) buttons {"OK"} default button "OK"',
                    "-e",
                    "end run",
                    msg,
                    "Quiz Helper — log",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        threading.Thread(target=alert_worker, daemon=True).start()

    def show_full_answer(self, _) -> None:
        text = self.full_answer
        subprocess.run(["pbcopy"], input=text, text=True, check=False)

        def alert_worker() -> None:
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    "on run argv",
                    "-e",
                    "activate",
                    "-e",
                    'display dialog (item 1 of argv) with title (item 2 of argv) buttons {"OK"} default button "OK"',
                    "-e",
                    "end run",
                    f"{text}\n\n(Skopiowano do schowka)",
                    "Pełna odpowiedź",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        threading.Thread(target=alert_worker, daemon=True).start()


def main() -> None:
    if sys.platform != "darwin":
        from quiz_helper.ui.tray_linux import main as linux_main

        linux_main()
        return
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    try:
        QuizMenuBarApp().run()
    finally:
        PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
