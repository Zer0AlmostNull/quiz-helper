"""Standalone CLI for searching indexed course materials (FTS5 / vector / hybrid)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from quiz_helper.cli.ask import ENV_PATH, load_env_file, resolve_materials_dir
from quiz_helper.config import SEARCH_MODES, get_search_mode
from quiz_helper.pipeline.index import render_pdf_hit_images, search_materials


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Przeszukuje zindeksowane materiały użytkownika (FTS5 / wektory / hybryda)."
    )
    parser.add_argument("query", help="Zapytanie tekstowe / słowa kluczowe do wyszukania.")
    parser.add_argument(
        "--dir",
        dest="materials_dir",
        default=None,
        help="Folder z materiałami (namespace w .cache/). Domyślnie aktywny folder.",
    )
    parser.add_argument("--limit", type=int, default=6, help="Maksymalna liczba fragmentów (domyślnie 6).")
    parser.add_argument("--max-chars", type=int, default=6000, help="Limit znaków w wyniku (domyślnie 6000).")
    parser.add_argument(
        "--mode",
        choices=SEARCH_MODES,
        default=None,
        help="Tryb wyszukiwania: fast, balanced lub best.",
    )
    parser.add_argument(
        "--render-pdf",
        action="store_true",
        help="Wyrenderuj pasujące strony PDF (do 2) jako obrazy JPG w /tmp do odczytu przez read_file.",
    )
    return parser.parse_args(argv)


def _resolve_target_dir(explicit_dir: str | None) -> Path | None:
    if explicit_dir:
        candidate = Path(explicit_dir).expanduser()
        return candidate if candidate.is_dir() else None
    return resolve_materials_dir()


def main(argv: list[str] | None = None) -> int:
    load_env_file(ENV_PATH)
    args = parse_args(argv if argv is not None else sys.argv[1:])

    target_dir = _resolve_target_dir(args.materials_dir)
    if target_dir is None:
        print("Brak aktywnego lub istniejącego folderu materiałów.", file=sys.stderr)
        return 1

    resolved_mode = get_search_mode(args.mode)
    hits = search_materials(
        target_dir,
        args.query,
        limit=args.limit,
        max_total_chars=args.max_chars,
        auto_sync=False,
        mode=resolved_mode,
    )

    if not hits:
        print(f"Brak trafień dla zapytania: {args.query!r} (folder: {target_dir}, tryb: {resolved_mode})")
        return 0

    sections = [
        f"--- [{hit.source_label}] (score: {hit.score:.4f}) ---\n{hit.content}"
        for hit in hits
    ]
    print("\n\n".join(sections))

    if args.render_pdf:
        ref_images = render_pdf_hit_images(hits, Path("/tmp"), max_images=2)
        if ref_images:
            print("\nWyrenderowane strony PDF (odczytaj narzędziem read_file):")
            for label, ref_path in ref_images:
                print(f"- {ref_path} ({label})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
