"""In-app global hotkey listener using Linux evdev (works on Wayland and X11)."""

from __future__ import annotations

import selectors
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

# Standard Linux input event codes (from linux/input-event-codes.h) so parsing
# and state tracking remain testable without opening /dev/input devices.
MODIFIER_KEYCODES: dict[int, str] = {
    29: "ctrl",    # KEY_LEFTCTRL
    97: "ctrl",    # KEY_RIGHTCTRL
    56: "alt",     # KEY_LEFTALT
    100: "alt",    # KEY_RIGHTALT
    42: "shift",   # KEY_LEFTSHIFT
    54: "shift",   # KEY_RIGHTSHIFT
    125: "super",  # KEY_LEFTMETA
    126: "super",  # KEY_RIGHTMETA
}

MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "opt": "alt",
    "option": "alt",
    "shift": "shift",
    "super": "super",
    "meta": "super",
    "cmd": "super",
    "command": "super",
    "win": "super",
}

KEY_ALIASES: dict[str, tuple[int, ...]] = {
    "esc": (1,),
    "escape": (1,),
    "1": (2,),
    "2": (3,),
    "3": (4,),
    "4": (5,),
    "5": (6,),
    "6": (7,),
    "7": (8,),
    "8": (9,),
    "9": (10,),
    "0": (11,),
    "minus": (12,),
    "-": (12,),
    "equal": (13,),
    "=": (13,),
    "backspace": (14,),
    "tab": (15,),
    "q": (16,),
    "w": (17,),
    "e": (18,),
    "r": (19,),
    "t": (20,),
    "y": (21,),
    "u": (22,),
    "i": (23,),
    "o": (24,),
    "p": (25,),
    "enter": (28,),
    "return": (28,),
    "a": (30,),
    "s": (31,),
    "d": (32,),
    "f": (33,),
    "g": (34,),
    "h": (35,),
    "j": (36,),
    "k": (37,),
    "l": (38,),
    "grave": (41,),
    "`": (41,),
    "~": (41,),
    "section": (41, 86),
    "§": (41, 86),
    "z": (44,),
    "x": (45,),
    "c": (46,),
    "v": (47,),
    "b": (48,),
    "n": (49,),
    "m": (50,),
    "space": (57,),
    "f1": (59,),
    "f2": (60,),
    "f3": (61,),
    "f4": (62,),
    "f5": (63,),
    "f6": (64,),
    "f7": (65,),
    "f8": (66,),
    "f9": (67,),
    "f10": (68,),
    "f11": (87,),
    "f12": (88,),
}


@dataclass(frozen=True)
class ParsedHotkey:
    """Normalized modifier set and matching evdev keycodes."""

    modifiers: frozenset[str]
    keycodes: frozenset[int]


def parse_hotkey(spec: str) -> ParsedHotkey:
    """Parse hotkey spec like 'ctrl+alt+q' into a ParsedHotkey."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return ParsedHotkey(frozenset(), frozenset())

    mods: set[str] = set()
    for part in parts[:-1]:
        norm = MODIFIER_ALIASES.get(part)
        if norm:
            mods.add(norm)

    codes = KEY_ALIASES.get(parts[-1], ())
    return ParsedHotkey(frozenset(mods), frozenset(codes))


class HotkeyState:
    """Tracks pressed modifier keys and matches key-down events against hotkeys."""

    def __init__(self, bindings: dict[str, ParsedHotkey]) -> None:
        self.bindings = bindings
        self._pressed_mod_codes: set[int] = set()

    @property
    def active_modifiers(self) -> frozenset[str]:
        return frozenset(
            MODIFIER_KEYCODES[c] for c in self._pressed_mod_codes if c in MODIFIER_KEYCODES
        )

    def handle_key(self, code: int, value: int) -> str | None:
        """Process an EV_KEY event (value: 0=up, 1=down, 2=repeat). Returns matched action name."""
        if code in MODIFIER_KEYCODES:
            if value == 1:
                self._pressed_mod_codes.add(code)
            elif value == 0:
                self._pressed_mod_codes.discard(code)
            return None

        if value != 1:
            return None

        active = self.active_modifiers
        for action, hk in self.bindings.items():
            if hk.keycodes and code in hk.keycodes and active == hk.modifiers:
                return action
        return None


def _is_keyboard_device(device) -> bool:
    """Return True if an evdev.InputDevice has EV_KEY with standard letter keys."""
    from evdev import ecodes

    caps = device.capabilities()
    keys = caps.get(ecodes.EV_KEY, [])
    return ecodes.KEY_A in keys and ecodes.KEY_Z in keys


class EvdevHotkeyListener(QObject):
    """Background evdev listener emitting Qt signals on configured hotkeys."""

    check_triggered = Signal()
    toggle_triggered = Signal()
    error_occurred = Signal(str)

    def __init__(self, check_spec: str, toggle_spec: str, log_path: Path | None = None) -> None:
        super().__init__()
        self._state = HotkeyState(
            {
                "check": parse_hotkey(check_spec),
                "toggle": parse_hotkey(toggle_spec),
            }
        )
        self._log_path = log_path
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)

    def _report_error(self, message: str) -> None:
        if self._log_path is not None:
            try:
                existing = self._log_path.read_text(encoding="utf-8") if self._log_path.exists() else ""
                if message not in existing:
                    self._log_path.write_text(
                        (existing.rstrip() + "\n" + message).strip() + "\n",
                        encoding="utf-8",
                    )
            except OSError:
                pass
        self.error_occurred.emit(message)

    def _run_loop(self) -> None:
        import evdev
        from evdev import ecodes

        devices: list[evdev.InputDevice] = []
        permission_denied = False
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
                if _is_keyboard_device(dev):
                    devices.append(dev)
                else:
                    dev.close()
            except PermissionError:
                permission_denied = True
            except OSError:
                continue

        if not devices:
            if permission_denied:
                self._report_error(
                    "Brak uprawnień do /dev/input/event* (evdev). "
                    "Uruchom: sudo usermod -aG input $USER i zaloguj się ponownie, "
                    "aby działały globalne skróty klawiszowe."
                )
            else:
                self._report_error("Nie wykryto żadnej klawiatury w /dev/input/event*.")
            return

        sel = selectors.DefaultSelector()
        for dev in devices:
            sel.register(dev, selectors.EVENT_READ)

        try:
            while not self._stop_event.is_set():
                for key, _ in sel.select(timeout=0.5):
                    dev = key.fileobj
                    try:
                        for event in dev.read():
                            if event.type != ecodes.EV_KEY:
                                continue
                            action = self._state.handle_key(event.code, event.value)
                            if action == "check":
                                self.check_triggered.emit()
                            elif action == "toggle":
                                self.toggle_triggered.emit()
                    except OSError:
                        try:
                            sel.unregister(dev)
                            dev.close()
                        except Exception:
                            pass
        finally:
            sel.close()
            for dev in devices:
                try:
                    dev.close()
                except Exception:
                    pass
