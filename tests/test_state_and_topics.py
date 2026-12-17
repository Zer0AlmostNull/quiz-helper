"""Tests for persistent QuizState (state.json) and topic/folder discovery."""

from __future__ import annotations

from pathlib import Path

from quiz_helper import config


def test_state_persistence_and_recents(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / ".cache" / "state.json"
    monkeypatch.setattr(config, "STATE_PATH", state_file)
    monkeypatch.setattr(config, "SEARCH_MODE_PATH", tmp_path / "none1")
    monkeypatch.setattr(config, "CLIPBOARD_AUTO_PATH", tmp_path / "none2")
    monkeypatch.setattr(config, "LEGACY_MATERIALS_DIR_PATH", tmp_path / "none3")
    monkeypatch.setattr(config, "LEGACY_TOPIC_PATH", tmp_path / "none4")
    monkeypatch.delenv("MATERIALS_DIR", raising=False)
    monkeypatch.delenv("QUIZ_TOPIC", raising=False)
    monkeypatch.delenv("QUIZ_SEARCH_MODE", raising=False)
    monkeypatch.delenv("CLIPBOARD_AUTO_COPY", raising=False)

    assert config.get_effective_materials_dir() == ""
    assert config.get_effective_topic() == ""
    assert config.get_search_mode() == "fast"
    assert config.is_auto_clipboard_enabled() is True

    config.update_state(
        materials_dir="/tmp/mat_a",
        topic="GIS",
        search_mode="best",
        clipboard_auto_copy=False,
        recent_materials_dir="/tmp/mat_a",
        recent_topic="GIS",
    )
    config.update_state(recent_materials_dir="/tmp/mat_b", recent_topic="SQL")
    config.update_state(recent_materials_dir="/tmp/mat_a")

    loaded = config.load_state()
    assert loaded.materials_dir == "/tmp/mat_a"
    assert loaded.topic == "GIS"
    assert loaded.search_mode == "best"
    assert loaded.clipboard_auto_copy is False
    assert loaded.recent_materials_dirs == ["/tmp/mat_a", "/tmp/mat_b"]
    assert loaded.recent_topics == ["SQL", "GIS"]

    assert config.get_effective_materials_dir() == "/tmp/mat_a"
    assert config.get_effective_topic() == "GIS"
    assert config.get_search_mode() == "best"
    assert config.is_auto_clipboard_enabled() is False


def test_env_coalescing_when_state_unset(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(config, "STATE_PATH", state_file)
    monkeypatch.setattr(config, "LEGACY_MATERIALS_DIR_PATH", tmp_path / "none3")
    monkeypatch.setattr(config, "LEGACY_TOPIC_PATH", tmp_path / "none4")
    monkeypatch.setenv("MATERIALS_DIR", "/data/course")
    monkeypatch.setenv("QUIZ_TOPIC", "Sieci")

    assert config.get_effective_materials_dir() == "/data/course"
    assert config.get_effective_topic() == "Sieci"

    # Explicit empty string in state.json (e.g. cleared in UI / Auto) overrides env
    config.update_state(materials_dir="", topic="")
    assert config.get_effective_materials_dir() == ""
    assert config.get_effective_topic() == ""


def test_discover_material_topics_and_subfolders(tmp_path: Path) -> None:
    root = tmp_path / "GIS"
    root.mkdir()
    (root / "Wyklad 1").mkdir()
    (root / "Bazy danych").mkdir()
    (root / ".hidden").mkdir()
    (root / "notes.md").write_text("hi", encoding="utf-8")

    subs = config.discover_material_subfolders(root)
    assert [p.name for p in subs] == ["Bazy danych", "Wyklad 1"]

    topics = config.discover_material_topics(root, recent_topics=["SQL", "gis", "Algorytmy"])
    assert topics == ["GIS", "Bazy danych", "Wyklad 1", "SQL", "Algorytmy"]
