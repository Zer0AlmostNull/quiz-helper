"""Capture a silent screenshot and query Antigravity CLI (subscription quota) for the answer."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from quiz_helper.config import (
    CLIPBOARD_ENTRY_PATH,
    ENV_PATH,
    get_effective_materials_dir,
    get_effective_topic,
    is_auto_clipboard_enabled,
)
from quiz_helper.pipeline.index import ocr_image_path, render_pdf_hit_images, search_materials

SHOT_PATH = Path("/tmp/quiz_shot.jpg")
ANSWER_PATH = Path("/tmp/quiz_answer.txt")
TOPIC_PATH = Path("/tmp/quiz_topic.txt")
MATERIALS_DIR_PATH = Path("/tmp/quiz_materials_dir.txt")
LOG_PATH = Path("/tmp/quiz_helper.log")
CHECK_PID_PATH = Path("/tmp/quiz_check.pid")

DEFAULT_AGY_CANDIDATES = (
    Path.home() / ".local" / "bin" / "agy",
    Path("/opt/homebrew/bin/agy"),
    Path("/usr/local/bin/agy"),
)
DEFAULT_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_TIMEOUT_SECONDS = 0

JSON_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "answer": {
                "type": "string",
                "description": (
                    "WYŁĄCZNIE najkrótsza poprawna odpowiedź: domyślnie numer pozycji "
                    "1, 2, 3, 4... (lub np. 1, 3 przy wielokrotnym wyborze) dla opcji w "
                    "kolumnie lub wierszu — zamiast liter A/B/C/D i zamiast słów Tak/Nie; "
                    "tylko gdy układ jest niejednoznaczny (np. siatka 2x2) lub brak opcji "
                    "(pytanie otwarte) — podaj literę (A, B, C...) albo najkrótszą "
                    "jednoznaczną odpowiedź słowną/liczbową. Bez kropki i bez wyjaśnień."
                ),
            },
            "question": {
                "type": "string",
                "description": (
                    "Zwięzła, czysta treść samego pytania widocznego na ekranie "
                    "(w jednej linii, bez elementów interfejsu, zakładek ani listy opcji)."
                ),
            },
            "answer_text": {
                "type": "string",
                "description": (
                    "Pełna treść wybranej opcji odpowiedzi (bez numeru/litery na początku). "
                    "Dla pytania otwartego identycznego z polem 'answer' zostaw pusty string."
                ),
            },
        },
        "required": ["answer", "question"],
    },
    ensure_ascii=False,
)


@dataclass(frozen=True)
class QuizResult:
    """Structured answer and question metadata returned by agy."""

    answer: str
    question: str = ""
    answer_text: str = ""


def format_clipboard_entry(answer: str, question: str = "", answer_text: str = "") -> str:
    """Format answer, question, and optional option text into a compact clipboard-history line."""
    clean_answer = " ".join(answer.split()) or "?"
    clean_question = " ".join(question.split())
    clean_answer_text = " ".join(answer_text.split())
    has_distinct_detail = bool(clean_answer_text) and (
        clean_answer_text.casefold() != clean_answer.casefold()
    )

    if clean_question:
        if has_distinct_detail:
            return f"[{clean_answer}] {clean_question} | Odp: {clean_answer_text}"
        return f"[{clean_answer}] {clean_question}"
    if has_distinct_detail:
        return f"[{clean_answer}] {clean_answer_text}"
    return clean_answer


def copy_to_clipboard(text: str) -> None:
    """Copy text to the OS clipboard if a clipboard utility is available."""
    if not text or text in ("?", "…", "!"):
        return
    if sys.platform == "darwin":
        if shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=text, text=True, check=False)
        return
    if shutil.which("wl-copy"):
        subprocess.run(
            ["wl-copy", "--"],
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    elif shutil.which("xclip"):
        subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    elif shutil.which("xsel"):
        subprocess.run(
            ["xsel", "--clipboard", "--input"],
            input=text,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ if unset."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def stop_previous_check() -> None:
    """Terminate an older ask_gemini process group if still running."""
    if not CHECK_PID_PATH.exists():
        return
    try:
        old_pgid = int(CHECK_PID_PATH.read_text(encoding="utf-8").strip())
        if old_pgid > 0 and old_pgid != os.getpid():
            os.killpg(old_pgid, signal.SIGKILL)
    except (ValueError, ProcessLookupError, PermissionError):
        pass
    finally:
        CHECK_PID_PATH.unlink(missing_ok=True)


def resolve_agy_bin() -> str:
    """Locate the agy CLI executable even in minimal launch environments."""
    configured = os.environ.get("AGY_BIN", "").strip()
    if configured:
        return str(Path(configured).expanduser())
    found = shutil.which("agy")
    if found:
        return found
    for candidate in DEFAULT_AGY_CANDIDATES:
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError(
        "Nie znaleziono polecenia 'agy'. Zainstaluj Antigravity CLI albo ustaw AGY_BIN w pliku .env."
    )


def resolve_topic() -> str:
    """Return active topic context from persistent state, legacy /tmp, or QUIZ_TOPIC env."""
    return get_effective_topic()


def resolve_materials_dir() -> Path | None:
    """Return active materials directory from persistent state, legacy /tmp, or MATERIALS_DIR env."""
    raw = get_effective_materials_dir()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_dir() else None


def build_materials_context(image_path: Path) -> tuple[str, list[tuple[str, Path]]]:
    """OCR image_path, search materials, and render top matching visual PDF slides."""
    for old_ref in Path("/tmp").glob("quiz_ref_*.jpg"):
        old_ref.unlink(missing_ok=True)

    materials_dir = resolve_materials_dir()
    if materials_dir is None:
        return "", []
    try:
        ocr_text = ocr_image_path(image_path)
        if not ocr_text:
            return "", []
        hits = search_materials(materials_dir, ocr_text, limit=6, max_total_chars=6000, auto_sync=False)
    except Exception as exc:
        print(f"Ostrzeżenie: błąd wyszukiwania materiałów ({exc})", file=sys.stderr)
        return "", []

    if not hits:
        return "", []

    sections = [
        f"--- [{hit.source_label}] ---\n{hit.content}"
        for hit in hits
    ]
    ref_images = render_pdf_hit_images(hits, Path("/tmp"), max_images=2)
    return "\n\n".join(sections), ref_images


def normalize_answer(raw_answer: str) -> str:
    """Normalize option labels (A, B, TAK/NIE) while preserving word/phrase casing."""
    cleaned = raw_answer.splitlines()[0].strip().rstrip(".") if raw_answer else "?"
    if not cleaned:
        return "?"
    if re.fullmatch(
        r"(?:[A-Za-z]|\d+)(?:\s*,\s*(?:[A-Za-z]|\d+))*|tak|nie|true|false",
        cleaned,
        re.IGNORECASE,
    ):
        return cleaned.upper()
    return cleaned


def _linux_screenshot_command(target_path: Path) -> list[str]:
    """Select the best available silent screenshot tool on Linux (KDE Plasma first)."""
    if shutil.which("spectacle"):
        return ["spectacle", "-b", "-n", "-o", str(target_path)]
    if shutil.which("grim"):
        return ["grim", str(target_path)]
    if shutil.which("maim"):
        return ["maim", str(target_path)]
    if shutil.which("scrot"):
        return ["scrot", "-o", str(target_path)]
    raise RuntimeError(
        "Brak narzędzia do zrzutów ekranu (zainstaluj spectacle, grim, maim lub scrot)."
    )


def _crop_and_save_jpg(src_path: Path, dst_path: Path, region: str) -> None:
    """Crop src_path to x,y,w,h (if region is set) and save as JPEG to dst_path."""
    from PIL import Image

    with Image.open(src_path) as img:
        if region:
            parts = [int(p.strip()) for p in region.split(",")]
            if len(parts) == 4:
                x, y, w, h = parts
                img = img.crop((x, y, x + w, y + h))
        img.convert("RGB").save(dst_path, format="JPEG", quality=92)


def capture_screenshot(output_path: Path) -> None:
    """Capture screen silently to output_path, optionally cropped to SCREEN_REGION."""
    region = os.environ.get("SCREEN_REGION", "").strip()
    if sys.platform == "darwin":
        cmd = ["screencapture", "-x", "-t", "jpg"]
        if region:
            cmd.extend(["-R", region])
        cmd.append(str(output_path))
        subprocess.run(cmd, check=True)
        return

    raw_png = output_path.with_suffix(".raw.png")
    try:
        cmd = _linux_screenshot_command(raw_png)
        subprocess.run(cmd, check=True)
        _crop_and_save_jpg(raw_png, output_path, region)
    finally:
        raw_png.unlink(missing_ok=True)


def _search_cli_command(materials_dir: Path) -> str:
    """Return the quiz-search shell command pinned to materials_dir."""
    candidate = Path(sys.executable).parent / "quiz-search"
    prefix = shlex.quote(str(candidate)) if candidate.exists() else f"{shlex.quote(sys.executable)} -m quiz_helper.cli.search"
    return f'{prefix} "<słowa kluczowe>" --dir {shlex.quote(str(materials_dir))}'


def query_agy_result(image_path: Path) -> QuizResult:
    """Ask agy in print mode to read image_path, prioritizing local materials if present."""
    agy_bin = resolve_agy_bin()
    model_name = os.environ.get("AGY_MODEL", DEFAULT_MODEL).strip()
    effort = os.environ.get("AGY_EFFORT", "").strip()
    timeout_sec = int(os.environ.get("AGY_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)).strip())
    topic = resolve_topic()
    materials_dir = resolve_materials_dir()
    materials_context, ref_images = build_materials_context(image_path)

    topic_hint = f" Dziedzina / kontekst pytania: {topic}." if topic else ""

    if ref_images:
        ref_list = "; ".join(f"{ref_path} ({label})" for label, ref_path in ref_images)
        ref_hint = (
            f" WAŻNE: Odczytaj także wyrenderowane strony ze slajdów narzędziem read_file, "
            f"ponieważ układ graficzny / tabela / rysunek na slajdzie rozstrzyga powiązania: {ref_list}."
        )
    else:
        ref_hint = ""

    search_hint = (
        f" Jeśli potrzebujesz innych fragmentów z materiałów (np. pod innymi słowami kluczowymi), "
        f"uruchom w shellu: {_search_cli_command(materials_dir)} (dodaj --render-pdf dla slajdów PDF z rysunkami)."
        if materials_dir is not None
        else ""
    )

    if materials_context:
        materials_block = (
            "\n\n=== MATERIAŁY UŻYTKOWNIKA (PRIORYTET) ===\n"
            f"{materials_context}\n"
            "=== KONIEC MATERIAŁÓW ===\n"
        )
        strategy_hint = (
            "Najpierw dokładnie sprawdź sekcję MATERIAŁY UŻYTKOWNIKA poniżej"
            f"{' oraz wyrenderowane strony PDF' if ref_images else ''}. "
            "Jeśli fragmenty z materiałów zawierają odpowiedź lub wyraźnie na nią wskazują, "
            "oprzyj się na nich bezpośrednio i NIE używaj search_web."
            f"{search_hint} "
            "Dopiero jeśli w materiałach nie ma odpowiedzi albo są niewystarczające, "
            "odpowiedz z własnej wiedzy lub użyj search_web (maksymalnie 1–2 krótkie zapytania)."
        )
    else:
        materials_block = ""
        strategy_hint = (
            f"{search_hint.strip() + ' ' if search_hint else ''}"
            "Jeśli znasz odpowiedź od razu, odpowiedz bezpośrednio bez użycia search_web. "
            "Jeśli pytanie jest trudne lub specjalistyczne i potrzebujesz weryfikacji, "
            "możesz użyć search_web (maksymalnie 1–2 krótkie zapytania), po czym od razu zwróć wynik."
        )

    prompt = (
        f"Odczytaj obraz {image_path} narzędziem read_file.{ref_hint} "
        f"{strategy_hint} "
        "Przeanalizuj pytanie lub zadanie testowe widoczne na obrazku."
        f"{topic_hint} "
        "W polu JSON 'answer' wpisz WYŁĄCZNIE najkrótszą poprawną odpowiedź według zasad formatu: "
        "1) Jeśli na ekranie są opcje wyboru w jednej kolumnie (od góry do dołu) lub w jednym wierszu (od lewej do prawej) — "
        "ZAWSZE podaj numer kolejnej pozycji: 1, 2, 3, 4... (albo np. 1, 3 przy wielokrotnym wyborze), "
        "ZAMIAST liter (A/B/C/D) i ZAMIAST słów (np. zamiast Tak/Nie lub nazwy opcji). "
        "2) Wyjątek: jeśli układ opcji jest siatką 2D (np. 2x2) i kolejność 1, 2, 3, 4 byłaby niejednoznaczna "
        "(nie wiadomo czy czytać wierszami czy kolumnami) — podaj wtedy literę opcji (A, B, C, D...), "
        "a jeśli brak liter, najkrótszą jednoznaczną nazwę tej opcji. "
        "3) Jeśli to pytanie otwarte lub uzupełnienie luki bez opcji wyboru — podaj samo brakujące słowo, "
        "phrasal verb lub wartość liczbową. "
        "Bez kropki i bez żadnego wyjaśnienia. "
        "Dodatkowo w polu JSON 'question' wpisz zwięzłą, czystą treść samego pytania z ekranu, "
        "a w 'answer_text' pełną treść wybranej opcji (lub pusty string dla pytania otwartego)."
        f"{materials_block}"
    )

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model_name,
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--output-format",
        "json",
        "--json-schema",
        JSON_SCHEMA,
    ]
    if timeout_sec > 0:
        cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    if effort:
        cmd.extend(["--effort", effort])

    proc = subprocess.Popen(
        cmd,
        cwd="/tmp",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        comm_timeout = (timeout_sec + 5) if timeout_sec > 0 else None
        stdout, stderr = proc.communicate(timeout=comm_timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise TimeoutError(f"Przekroczono limit czasu ({timeout_sec}s) oczekiwania na odpowiedź.")

    if proc.returncode != 0:
        err_msg = stderr.strip() or stdout.strip() or f"Exit code {proc.returncode}"
        raise RuntimeError(f"agy failed: {err_msg}")

    payload = json.loads(stdout)
    structured = payload.get("structured_output") or {}
    raw_answer = str(structured.get("answer") or payload.get("response") or "").strip()
    raw_question = str(structured.get("question") or "").strip()
    raw_answer_text = str(structured.get("answer_text") or "").strip()
    return QuizResult(
        answer=normalize_answer(raw_answer),
        question=" ".join(raw_question.split()),
        answer_text=" ".join(raw_answer_text.split()),
    )


def query_agy(image_path: Path) -> str:
    """Ask agy in print mode and return only the short normalized answer string."""
    return query_agy_result(image_path).answer


def main() -> int:
    load_env_file(ENV_PATH)
    stop_previous_check()

    try:
        os.setsid()
    except PermissionError:
        pass
    CHECK_PID_PATH.write_text(str(os.getpgrp()), encoding="utf-8")

    ANSWER_PATH.write_text("…", encoding="utf-8")
    CLIPBOARD_ENTRY_PATH.write_text("", encoding="utf-8")

    try:
        capture_screenshot(SHOT_PATH)
        result = query_agy_result(SHOT_PATH)
        entry = format_clipboard_entry(result.answer, result.question, result.answer_text)
        CLIPBOARD_ENTRY_PATH.write_text(entry, encoding="utf-8")
        ANSWER_PATH.write_text(result.answer, encoding="utf-8")
        if is_auto_clipboard_enabled():
            copy_to_clipboard(entry)
        print(result.answer)
        return 0
    except Exception as exc:
        ANSWER_PATH.write_text("!", encoding="utf-8")
        LOG_PATH.write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        CHECK_PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
