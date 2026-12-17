"""Shared project paths and persistent user state anchored at the repository root."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = PROJECT_ROOT / ".env"
CACHE_DIR = PROJECT_ROOT / ".cache"
STATE_PATH = CACHE_DIR / "state.json"

SEARCH_MODES = ("fast", "balanced", "best")
DEFAULT_SEARCH_MODE = "fast"
DEFAULT_SEMANTIC_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
SEARCH_MODE_PATH = Path("/tmp/quiz_search_mode.txt")
CLIPBOARD_ENTRY_PATH = Path("/tmp/quiz_clipboard.txt")
CLIPBOARD_AUTO_PATH = Path("/tmp/quiz_clipboard_auto.txt")
LEGACY_MATERIALS_DIR_PATH = Path("/tmp/quiz_materials_dir.txt")
LEGACY_TOPIC_PATH = Path("/tmp/quiz_topic.txt")


@dataclass
class QuizState:
    """Persistent user preferences stored in .cache/state.json."""

    materials_dir: str | None = None
    topic: str | None = None
    search_mode: str | None = None
    clipboard_auto_copy: bool | None = None
    recent_materials_dirs: list[str] = field(default_factory=list)
    recent_topics: list[str] = field(default_factory=list)


def _push_recent(items: list[str], value: str, max_items: int = 8) -> list[str]:
    clean = value.strip()
    if not clean:
        return list(items)
    updated = [clean, *[item for item in items if item != clean]]
    return updated[:max_items]


def load_state(state_path: Path | None = None) -> QuizState:
    """Load QuizState from disk, returning defaults if missing or invalid."""
    target = state_path or STATE_PATH
    if not target.exists():
        return QuizState()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return QuizState()
    except (OSError, json.JSONDecodeError):
        return QuizState()

    def _opt_str(key: str) -> str | None:
        val = raw.get(key)
        return str(val) if isinstance(val, str) else None

    def _opt_bool(key: str) -> bool | None:
        val = raw.get(key)
        return val if isinstance(val, bool) else None

    def _str_list(key: str) -> list[str]:
        val = raw.get(key)
        if not isinstance(val, list):
            return []
        return [str(x).strip() for x in val if isinstance(x, str) and str(x).strip()]

    return QuizState(
        materials_dir=_opt_str("materials_dir"),
        topic=_opt_str("topic"),
        search_mode=_opt_str("search_mode"),
        clipboard_auto_copy=_opt_bool("clipboard_auto_copy"),
        recent_materials_dirs=_str_list("recent_materials_dirs"),
        recent_topics=_str_list("recent_topics"),
    )


def save_state(state: QuizState, state_path: Path | None = None) -> None:
    """Atomically persist QuizState to disk."""
    target = state_path or STATE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(target)


_UNSET = object()


def update_state(
    *,
    materials_dir: str | None | object = _UNSET,
    topic: str | None | object = _UNSET,
    search_mode: str | None | object = _UNSET,
    clipboard_auto_copy: bool | None | object = _UNSET,
    recent_materials_dir: str | None = None,
    recent_topic: str | None = None,
    state_path: Path | None = None,
) -> QuizState:
    """Load, update specified fields, and persist QuizState."""
    state = load_state(state_path)
    if materials_dir is not _UNSET:
        state.materials_dir = materials_dir  # type: ignore[assignment]
    if topic is not _UNSET:
        state.topic = topic  # type: ignore[assignment]
    if search_mode is not _UNSET:
        state.search_mode = search_mode  # type: ignore[assignment]
    if clipboard_auto_copy is not _UNSET:
        state.clipboard_auto_copy = clipboard_auto_copy  # type: ignore[assignment]
    if recent_materials_dir:
        state.recent_materials_dirs = _push_recent(state.recent_materials_dirs, recent_materials_dir)
    if recent_topic:
        state.recent_topics = _push_recent(state.recent_topics, recent_topic)
    save_state(state, state_path)
    return state


def get_effective_materials_dir() -> str:
    """Coalesce materials_dir: state.json -> legacy /tmp -> MATERIALS_DIR env."""
    state = load_state()
    if state.materials_dir is not None:
        return state.materials_dir.strip()
    if LEGACY_MATERIALS_DIR_PATH.exists():
        try:
            raw = LEGACY_MATERIALS_DIR_PATH.read_text(encoding="utf-8").strip()
            if raw:
                return raw
        except OSError:
            pass
    return os.environ.get("MATERIALS_DIR", "").strip()


def get_effective_topic() -> str:
    """Coalesce topic: state.json -> legacy /tmp -> QUIZ_TOPIC env."""
    state = load_state()
    if state.topic is not None:
        return state.topic.strip()
    if LEGACY_TOPIC_PATH.exists():
        try:
            raw = LEGACY_TOPIC_PATH.read_text(encoding="utf-8").strip()
            if raw:
                return raw
        except OSError:
            pass
    return os.environ.get("QUIZ_TOPIC", "").strip()


def discover_material_subfolders(materials_dir: Path | None) -> list[Path]:
    """Return sorted non-hidden immediate subdirectories of materials_dir."""
    if materials_dir is None or not materials_dir.is_dir():
        return []
    try:
        return sorted(
            (p for p in materials_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=lambda p: p.name.casefold(),
        )
    except OSError:
        return []


def discover_material_topics(
    materials_dir: Path | None,
    recent_topics: list[str] | None = None,
) -> list[str]:
    """Collect deduplicated topic candidates from materials_dir, its subfolders, and recents."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        clean = name.strip()
        if not clean:
            return
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            candidates.append(clean)

    if materials_dir is not None and materials_dir.is_dir():
        _add(materials_dir.name)
        for sub in discover_material_subfolders(materials_dir):
            _add(sub.name)

    for recent in recent_topics or []:
        _add(recent)

    return candidates


def is_auto_clipboard_enabled() -> bool:
    """Return whether completed answers should be copied to the clipboard automatically."""
    if CLIPBOARD_AUTO_PATH.exists():
        try:
            raw = CLIPBOARD_AUTO_PATH.read_text(encoding="utf-8").strip().lower()
            if raw in ("1", "true", "yes", "on"):
                return True
            if raw in ("0", "false", "no", "off"):
                return False
        except OSError:
            pass

    state = load_state()
    if state.clipboard_auto_copy is not None:
        return state.clipboard_auto_copy

    env_val = (os.environ.get("CLIPBOARD_AUTO_COPY") or "true").strip().lower()
    return env_val not in ("0", "false", "no", "off")


def get_search_mode(mode: str | None = None) -> str:
    """Return validated search mode ('fast', 'balanced', or 'best')."""
    if mode:
        candidate = mode.strip().lower()
        return candidate if candidate in SEARCH_MODES else DEFAULT_SEARCH_MODE

    if SEARCH_MODE_PATH.exists():
        try:
            file_mode = SEARCH_MODE_PATH.read_text(encoding="utf-8").strip().lower()
            if file_mode in SEARCH_MODES:
                return file_mode
        except OSError:
            pass

    state = load_state()
    if state.search_mode:
        state_mode = state.search_mode.strip().lower()
        if state_mode in SEARCH_MODES:
            return state_mode

    env_mode = (os.environ.get("QUIZ_SEARCH_MODE") or "").strip().lower()
    return env_mode if env_mode in SEARCH_MODES else DEFAULT_SEARCH_MODE


def get_semantic_model() -> str:
    """Return configured FastEmbed semantic model identifier."""
    return (os.environ.get("QUIZ_SEMANTIC_MODEL") or DEFAULT_SEMANTIC_MODEL).strip()
