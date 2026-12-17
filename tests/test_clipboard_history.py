"""Tests for clipboard history formatting, auto-copy config, and structured agy results."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from quiz_helper import config
from quiz_helper.cli import ask


def test_format_clipboard_entry_multiple_choice() -> None:
    entry = ask.format_clipboard_entry(
        "2",
        "Co oznacza\nskrót   GIS?",
        "System Informacji   Geograficznej",
    )
    assert entry == "[2] Co oznacza skrót GIS? | Odp: System Informacji Geograficznej"


def test_format_clipboard_entry_open_ended_skips_duplicate_detail() -> None:
    assert ask.format_clipboard_entry("Paris", "Capital of France?", "paris") == "[Paris] Capital of France?"
    assert ask.format_clipboard_entry("42", "Answer to everything?") == "[42] Answer to everything?"


def test_format_clipboard_entry_missing_question_fallbacks() -> None:
    assert ask.format_clipboard_entry("A", "", "PostgreSQL") == "[A] PostgreSQL"
    assert ask.format_clipboard_entry("3", "", "") == "3"


def test_is_auto_clipboard_enabled_precedence(tmp_path: Path, monkeypatch) -> None:
    auto_file = tmp_path / "quiz_clipboard_auto.txt"
    monkeypatch.setattr(config, "CLIPBOARD_AUTO_PATH", auto_file)
    monkeypatch.delenv("CLIPBOARD_AUTO_COPY", raising=False)

    assert config.is_auto_clipboard_enabled() is True

    monkeypatch.setenv("CLIPBOARD_AUTO_COPY", "false")
    assert config.is_auto_clipboard_enabled() is False

    auto_file.write_text("1", encoding="utf-8")
    assert config.is_auto_clipboard_enabled() is True

    auto_file.write_text("0", encoding="utf-8")
    assert config.is_auto_clipboard_enabled() is False


def test_query_agy_result_parses_question_and_answer_text(tmp_path: Path, monkeypatch) -> None:
    shot = tmp_path / "shot.jpg"
    shot.write_bytes(b"fake")

    monkeypatch.setattr(ask, "resolve_agy_bin", lambda: "/usr/bin/agy")
    monkeypatch.setattr(ask, "resolve_topic", lambda: "")
    monkeypatch.setattr(ask, "resolve_materials_dir", lambda: None)
    monkeypatch.setattr(ask, "build_materials_context", lambda _p: ("", []))

    payload = {
        "structured_output": {
            "answer": "b",
            "question": "Który format jest wektorowy?",
            "answer_text": "Shapefile",
        }
    }

    class FakeProc:
        returncode = 0
        pid = 12345

        def communicate(self, timeout=None):
            return json.dumps(payload), ""

    monkeypatch.setattr(ask.subprocess, "Popen", lambda *a, **kw: FakeProc())

    result = ask.query_agy_result(shot)
    assert result == ask.QuizResult(
        answer="B",
        question="Który format jest wektorowy?",
        answer_text="Shapefile",
    )
    assert ask.query_agy(shot) == "B"


def test_copy_to_clipboard_skips_status_symbols(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(ask.sys, "platform", "linux")
    monkeypatch.setattr(ask.shutil, "which", lambda cmd: "/usr/bin/wl-copy" if cmd == "wl-copy" else None)
    monkeypatch.setattr(
        ask.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0),
    )

    ask.copy_to_clipboard("?")
    ask.copy_to_clipboard("…")
    ask.copy_to_clipboard("!")
    assert calls == []

    ask.copy_to_clipboard("[2] Pytanie | Odp: Opcja")
    assert calls == [["wl-copy", "--"]]
