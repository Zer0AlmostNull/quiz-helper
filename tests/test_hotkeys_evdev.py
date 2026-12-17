"""Unit tests for evdev hotkey parsing and key state matching."""

from quiz_helper.ui.hotkeys_evdev import HotkeyState, parse_hotkey


def test_parse_hotkey_modifiers_and_aliases() -> None:
    hk = parse_hotkey("Ctrl + Alt + Q")
    assert hk.modifiers == frozenset({"ctrl", "alt"})
    assert hk.keycodes == frozenset({16})

    hk_super = parse_hotkey("super+shift+f8")
    assert hk_super.modifiers == frozenset({"super", "shift"})
    assert hk_super.keycodes == frozenset({66})

    hk_empty = parse_hotkey("")
    assert hk_empty.modifiers == frozenset()
    assert hk_empty.keycodes == frozenset()


def test_hotkey_state_matches_press_and_ignores_repeat_or_mismatch() -> None:
    state = HotkeyState(
        {
            "check": parse_hotkey("ctrl+alt+q"),
            "toggle": parse_hotkey("ctrl+alt+h"),
        }
    )

    # Press Q without modifiers -> no match
    assert state.handle_key(16, 1) is None
    assert state.handle_key(16, 0) is None

    # Hold LeftCtrl (29) + LeftAlt (56)
    assert state.handle_key(29, 1) is None
    assert state.handle_key(56, 1) is None

    # Press Q (16) -> matches "check"
    assert state.handle_key(16, 1) == "check"
    # Key repeat (value=2) -> ignored
    assert state.handle_key(16, 2) is None
    # Key release (value=0) -> ignored
    assert state.handle_key(16, 0) is None

    # Press H (35) while modifiers still held -> matches "toggle"
    assert state.handle_key(35, 1) == "toggle"
    assert state.handle_key(35, 0) is None

    # Release LeftAlt (56) -> only ctrl held, Q should not match
    assert state.handle_key(56, 0) is None
    assert state.handle_key(16, 1) is None
