"""Standalone CLI script to pre-convert and index course materials before asking questions."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from quiz_helper.cli.ask import ENV_PATH, load_env_file, resolve_materials_dir
from quiz_helper.config import SEARCH_MODES, get_search_mode, update_state
from quiz_helper.pipeline.index import extracted_dir_for_dir, sync_index, vectors_path_for_db


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Konwertuje materiały (PDF, PPTX, MD, TXT) do zoptymalizowanego indeksu przed pierwszym pytaniem."
    )
    parser.add_argument(
        "folder",
        nargs="?",
        help="Opcjonalna ścieżka do folderu z materiałami (zapisze ją jako aktywną).",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Wymuś ponowne przetworzenie wszystkich plików od zera.",
    )
    parser.add_argument(
        "--mode",
        choices=SEARCH_MODES,
        default=None,
        help="Profil wyszukiwania: fast (FTS5), balanced (FTS5 + fallback), best (hybryda).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    load_env_file(ENV_PATH)
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if args.folder:
        target = Path(args.folder).expanduser().resolve()
        if not target.is_dir():
            print(f"Błąd: folder nie istnieje: {target}", file=sys.stderr)
            return 1
        update_state(materials_dir=str(target), recent_materials_dir=str(target))
    else:
        target = resolve_materials_dir()
        if target is None:
            print(
                "Brak wybranego folderu materiałów. Podaj ścieżkę jako argument albo wybierz folder w menu barze.",
                file=sys.stderr,
            )
            return 1

    mode = get_search_mode(args.mode)
    build_vectors = mode in ("balanced", "best")
    print(f"Przygotowanie materiałów z: {target} (tryb: {mode})")
    t0 = time.perf_counter()

    def on_progress(idx: int, total: int, path: Path) -> None:
        print(f"  [{idx}/{total}] Przetwarzam: {path.relative_to(target)}")

    db_path, stats = sync_index(
        target,
        force_rebuild=args.rebuild,
        on_progress=on_progress,
        build_vectors=build_vectors,
    )
    elapsed = time.perf_counter() - t0
    md_dir = extracted_dir_for_dir(target)

    print(
        f"Gotowe w {elapsed:.2f}s | plików: {stats.total_files} "
        f"(zaktualizowano: {stats.updated_files}) | fragmentów: {stats.total_chunks}"
    )
    print(f"Indeks SQLite: {db_path}")
    vecs_path = vectors_path_for_db(db_path)
    if build_vectors and vecs_path.exists():
        print(f"Indeks wektorowy: {vecs_path}")
    print(f"Czyste pliki Markdown: {md_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
