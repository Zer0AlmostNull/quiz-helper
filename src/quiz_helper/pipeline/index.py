"""Local SQLite FTS5 indexer & Apple Vision OCR searcher for course materials."""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from quiz_helper.config import CACHE_DIR, get_search_mode, get_semantic_model
from quiz_helper.pipeline.markdown import extract_and_chunk_file

SUPPORTED_EXTS = {".pdf", ".pptx", ".md", ".txt", ".doc", ".docx", ".xlsx", ".html", ".htm"}
SCHEMA_VERSION = 3

STOPWORDS = {
    "aby", "ale", "albo", "ani", "bez", "będzie", "być", "co", "czy", "dla",
    "do", "gdzie", "gdy", "go", "ich", "ile", "jak", "jaka", "jaki", "jakie",
    "jest", "jeszcze", "jeśli", "już", "kiedy", "kto", "który", "która",
    "które", "których", "lub", "ma", "mają", "mamy", "między", "może", "można",
    "na", "nad", "nie", "nim", "od", "oraz", "po", "pod", "ponieważ", "powinniśmy",
    "przez", "przy", "się", "są", "tak", "te", "ten", "też", "to", "tym",
    "w", "we", "według", "więc", "wśród", "z", "za", "ze", "żeby",
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "what", "which", "when", "where", "how", "can", "should", "not", "into",
    "edit", "file", "view", "tools", "help", "show", "answer", "more", "anki",
    "again", "hard", "good", "easy", "user",
}


@dataclass
class MaterialHit:
    file_path: Path
    page_num: int | None
    source_label: str
    content: str
    score: float


@dataclass
class IndexStats:
    total_files: int
    updated_files: int
    total_chunks: int


def ocr_image_bytes(data: bytes) -> str:
    """Run Apple Vision OCR on macOS or RapidOCR on non-macOS."""
    if sys.platform != "darwin":
        from quiz_helper.pipeline.markdown import _default_non_darwin_ocr

        return _default_non_darwin_ocr(data)

    import Vision
    from Foundation import NSData

    ns_data = NSData.dataWithBytes_length_(data, len(data))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(ns_data, None)
    return _run_vision_ocr(handler)


def ocr_image_path(image_path: Path) -> str:
    """Run Apple Vision OCR on macOS or RapidOCR on non-macOS."""
    if sys.platform != "darwin":
        from quiz_helper.pipeline.markdown import _default_non_darwin_ocr

        return _default_non_darwin_ocr(image_path.read_bytes())

    import Vision
    from Foundation import NSURL

    url = NSURL.fileURLWithPath_(str(image_path))
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(url, None)
    return _run_vision_ocr(handler)


def _run_vision_ocr(handler) -> str:
    import Vision

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setUsesLanguageCorrection_(True)
    request.setRecognitionLanguages_(["pl-PL", "en-US"])

    success, error = handler.performRequests_error_([request], None)
    if not success:
        raise RuntimeError(f"Vision OCR failed: {error}")

    lines: list[str] = []
    for obs in request.results() or []:
        candidates = obs.topCandidates_(1)
        if candidates and len(candidates) > 0:
            lines.append(str(candidates[0].string()))
    return "\n".join(lines).strip()


def extract_file_chunks(path: Path, root_dir: Path) -> list[tuple[int | None, str, str]]:
    """Extract (page_or_slide_num, source_label, text) chunks via unified Markdown pipeline."""
    ocr_fn = ocr_image_bytes if sys.platform == "darwin" else None
    chunks = extract_and_chunk_file(path, root_dir, ocr_fn=ocr_fn)
    return [(c.page_num, c.source_label, c.content) for c in chunks]


def _dir_digest(root_dir: Path) -> str:
    return hashlib.sha1(str(root_dir.resolve()).encode("utf-8")).hexdigest()[:12]


def db_path_for_dir(root_dir: Path) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"materials_{_dir_digest(root_dir)}.sqlite"


def extracted_dir_for_dir(root_dir: Path) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"extracted_{_dir_digest(root_dir)}"


def _markdown_mirror_path(extracted_root: Path, rel_path: str) -> Path:
    return extracted_root / Path(f"{rel_path}.md")


def _write_markdown_mirror(
    extracted_root: Path,
    rel_path: str,
    chunks: list[tuple[int | None, str, str]],
) -> None:
    out_path = _markdown_mirror_path(extracted_root, rel_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sections = [f"## {label}\n\n{content}" for _, label, content in chunks]
    body = f"# {rel_path}\n\n" + "\n\n---\n\n".join(sections) if sections else f"# {rel_path}\n"
    out_path.write_text(body, encoding="utf-8")


def _has_current_schema(conn: sqlite3.Connection) -> bool:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        return False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(chunks)")}
    return "page_num" in cols


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    existing_tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if existing_tables and not _has_current_schema(conn):
        conn.execute("DROP TABLE IF EXISTS chunks_fts")
        conn.execute("DROP TABLE IF EXISTS chunks")
        conn.execute("DROP TABLE IF EXISTS files")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS files ("
        "path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chunks ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "path TEXT NOT NULL, "
        "page_num INTEGER, "
        "source_label TEXT NOT NULL, "
        "content TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
        "source_label, content, tokenize='unicode61 remove_diacritics 2', prefix='2 3')"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path)")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def fold_polish(text: str) -> str:
    """Fold Polish ł/Ł and strip combining diacritics for consistent FTS5 matching."""
    text = text.replace("ł", "l").replace("Ł", "L")
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _scan_supported_files(root: Path) -> dict[str, tuple[int, int]]:
    current_files: dict[str, tuple[int, int]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            continue
        st = path.stat()
        current_files[str(path)] = (st.st_mtime_ns, st.st_size)
    return current_files


def get_index_status(root_dir: Path) -> IndexStats | None:
    """Return existing index stats if already built with current schema and up to date."""
    root = root_dir.expanduser().resolve()
    if not root.is_dir():
        return None
    db_path = db_path_for_dir(root)
    if not db_path.exists():
        return None

    current_files = _scan_supported_files(root)
    with sqlite3.connect(db_path) as conn:
        if not _has_current_schema(conn):
            return None
        _init_db(conn)
        existing = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT path, mtime_ns, size FROM files")
        }
        if existing != current_files:
            return None
        total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

    return IndexStats(
        total_files=len(current_files),
        updated_files=0,
        total_chunks=total_chunks,
    )


def vectors_path_for_db(db_path: Path) -> Path:
    """Return path to the companion dense vector cache for a SQLite index."""
    return db_path.with_suffix(".vecs.npz")


def _compute_corpus_signature(conn: sqlite3.Connection) -> str:
    count, max_id = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM chunks").fetchone()
    return f"{count}:{max_id}"


_EMBEDDING_CACHE: dict[str, object] = {}


def _get_embedder(model_name: str):
    embedder = _EMBEDDING_CACHE.get(model_name)
    if embedder is None:
        from fastembed import TextEmbedding

        embedder = TextEmbedding(model_name)
        _EMBEDDING_CACHE[model_name] = embedder
    return embedder


def build_semantic_index(
    db_path: Path,
    model_name: str | None = None,
    force_rebuild: bool = False,
) -> Path | None:
    """Encode chunks stored in SQLite into a normalized float32 .vecs.npz matrix."""
    resolved_model = model_name or get_semantic_model()
    vecs_path = vectors_path_for_db(db_path)

    with sqlite3.connect(db_path) as conn:
        signature = _compute_corpus_signature(conn)
        if not force_rebuild and vecs_path.exists():
            try:
                import numpy as np

                with np.load(vecs_path, allow_pickle=False) as data:
                    if str(data["signature"].item()) == signature and str(data["model"].item()) == resolved_model:
                        return vecs_path
            except Exception:
                pass

        rows = conn.execute("SELECT id, source_label, content FROM chunks ORDER BY id").fetchall()

    if not rows:
        vecs_path.unlink(missing_ok=True)
        return None

    try:
        import numpy as np

        embedder = _get_embedder(resolved_model)
    except ImportError:
        print(
            "Ostrzeżenie: brak pakietu 'fastembed' (zainstaluj: uv sync --extra semantic); używam trybu fast.",
            file=sys.stderr,
        )
        return None

    chunk_ids = np.array([row[0] for row in rows], dtype=np.int64)
    texts = [f"{row[1]}\n{row[2]}" for row in rows]
    vecs = np.array(list(embedder.embed(texts, batch_size=32)), dtype=np.float32)
    norms = np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12, None)
    vecs = vecs / norms

    tmp_path = vecs_path.with_suffix(".tmp.npz")
    np.savez(
        tmp_path,
        vecs=vecs,
        chunk_ids=chunk_ids,
        signature=np.array(signature),
        model=np.array(resolved_model),
    )
    tmp_path.replace(vecs_path)
    return vecs_path


def sync_index(
    root_dir: Path,
    force_rebuild: bool = False,
    on_progress: Callable[[int, int, Path], None] | None = None,
    build_vectors: bool = False,
) -> tuple[Path, IndexStats]:
    """Incrementally convert supported files into clean Markdown mirrors and SQLite FTS5."""
    root = root_dir.expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Folder materiałów nie istnieje: {root}")

    db_path = db_path_for_dir(root)
    extracted_root = extracted_dir_for_dir(root)
    if force_rebuild:
        db_path.unlink(missing_ok=True)
        vectors_path_for_db(db_path).unlink(missing_ok=True)
        shutil.rmtree(extracted_root, ignore_errors=True)

    current_files = _scan_supported_files(root)
    updated_files = 0

    with sqlite3.connect(db_path) as conn:
        _init_db(conn)
        existing = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT path, mtime_ns, size FROM files")
        }

        removed = set(existing.keys()) - set(current_files.keys())
        for path_str in removed:
            _delete_file_rows(conn, path_str)
            try:
                rel = str(Path(path_str).relative_to(root))
                _markdown_mirror_path(extracted_root, rel).unlink(missing_ok=True)
            except ValueError:
                pass
            updated_files += 1

        to_process = [
            (path_str, meta)
            for path_str, meta in current_files.items()
            if existing.get(path_str) != meta
        ]
        total_todo = len(to_process)

        for idx, (path_str, meta) in enumerate(to_process, start=1):
            src_path = Path(path_str)
            if on_progress is not None:
                on_progress(idx, total_todo, src_path)

            _delete_file_rows(conn, path_str)
            chunks = extract_file_chunks(src_path, root)
            rel_path = str(src_path.relative_to(root))
            _write_markdown_mirror(extracted_root, rel_path, chunks)

            for page_num, source_label, content in chunks:
                cur = conn.execute(
                    "INSERT INTO chunks (path, page_num, source_label, content) VALUES (?, ?, ?, ?)",
                    (path_str, page_num, source_label, content),
                )
                conn.execute(
                    "INSERT INTO chunks_fts (rowid, source_label, content) VALUES (?, ?, ?)",
                    (cur.lastrowid, fold_polish(source_label), fold_polish(content)),
                )
            conn.execute(
                "INSERT OR REPLACE INTO files (path, mtime_ns, size) VALUES (?, ?, ?)",
                (path_str, meta[0], meta[1]),
            )
            updated_files += 1

        total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        conn.commit()

    if build_vectors and total_chunks > 0:
        build_semantic_index(db_path, force_rebuild=force_rebuild)

    return db_path, IndexStats(
        total_files=len(current_files),
        updated_files=updated_files,
        total_chunks=total_chunks,
    )


def _delete_file_rows(conn: sqlite3.Connection, path_str: str) -> None:
    rowids = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE path = ?", (path_str,))]
    for rid in rowids:
        conn.execute("DELETE FROM chunks_fts WHERE rowid = ?", (rid,))
    conn.execute("DELETE FROM chunks WHERE path = ?", (path_str,))
    conn.execute("DELETE FROM files WHERE path = ?", (path_str,))


_FOLDED_STOPWORDS = {fold_polish(w).lower() for w in STOPWORDS}


def build_fts_queries(query_text: str, max_terms: int = 24) -> tuple[str, str]:
    """Turn OCR text into tiered (AND, OR) FTS5 queries with Polish folding and acronym support."""
    folded = fold_polish(query_text)
    raw_tokens = re.findall(r"[0-9A-Za-z_]+", folded)
    clean_tokens: list[str] = []
    seen_tok: set[str] = set()

    for raw_tok in raw_tokens:
        tok = raw_tok.lower()
        is_short_acronym = len(tok) == 2 and (
            raw_tok.isupper() or any(ch.isdigit() for ch in raw_tok)
        )
        if (len(tok) < 3 and not is_short_acronym) or tok in _FOLDED_STOPWORDS or tok in seen_tok:
            continue
        seen_tok.add(tok)
        clean_tokens.append(tok)

    if not clean_tokens:
        return "", ""

    terms: list[str] = []
    seen_terms: set[str] = set()
    for tok in clean_tokens:
        candidates = [f'"{tok}"']
        if len(tok) >= 6:
            candidates.append(f"{tok[:-2]}*")
        for cand in candidates:
            if cand not in seen_terms:
                seen_terms.add(cand)
                terms.append(cand)
            if len(terms) >= max_terms:
                break
        if len(terms) >= max_terms:
            break

    top_distinctive = sorted(clean_tokens, key=lambda t: (-len(t), clean_tokens.index(t)))[:5]
    and_terms = [f"{t[:-2]}*" if len(t) >= 6 else f'"{t}"' for t in top_distinctive]
    and_query = " AND ".join(and_terms) if len(and_terms) >= 2 else ""
    or_query = " OR ".join(terms)
    return and_query, or_query


def build_fts_query(query_text: str) -> str:
    """Turn OCR text into a forgiving FTS5 OR query with Polish stem prefixes."""
    _, or_query = build_fts_queries(query_text)
    return or_query


def _run_fts_ranked_ids(
    conn: sqlite3.Connection,
    query_text: str,
    limit: int,
) -> list[tuple[int, float]]:
    and_query, or_query = build_fts_queries(query_text)
    if not or_query:
        return []

    rows: list[tuple[int, float]] = []
    if and_query:
        rows = conn.execute(
            """
            SELECT c.id, bm25(chunks_fts, 0.2, 1.0) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (and_query, limit),
        ).fetchall()

    if len(rows) < min(3, limit):
        or_rows = conn.execute(
            """
            SELECT c.id, bm25(chunks_fts, 0.2, 1.0) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (or_query, limit),
        ).fetchall()
        seen_ids = {r[0] for r in rows}
        for rid, rank in or_rows:
            if rid not in seen_ids:
                rows.append((rid, rank))
                seen_ids.add(rid)
            if len(rows) >= limit:
                break

    return rows[:limit]


def _run_semantic_ranked_ids(
    db_path: Path,
    query_text: str,
    limit: int,
) -> list[tuple[int, float]]:
    vecs_path = build_semantic_index(db_path)
    if vecs_path is None or not vecs_path.exists():
        return []

    try:
        import numpy as np

        resolved_model = get_semantic_model()
        embedder = _get_embedder(resolved_model)
        with np.load(vecs_path, allow_pickle=False) as data:
            vecs = data["vecs"]
            chunk_ids = data["chunk_ids"]
        qv = np.array(list(embedder.embed([query_text])), dtype=np.float32)[0]
        qv = qv / max(float(np.linalg.norm(qv)), 1e-12)
        sims = vecs @ qv
        top_k = min(limit, len(chunk_ids))
        top_idx = np.argsort(-sims)[:top_k]
        return [(int(chunk_ids[i]), float(sims[i])) for i in top_idx]
    except Exception as exc:
        print(f"Ostrzeżenie: błąd wyszukiwania semantycznego ({exc}); używam FTS5.", file=sys.stderr)
        return []


def _weighted_rrf_ids(
    ranked_lists: list[tuple[list[int], float]],
    limit: int,
    k: int = 60,
) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for doc_ids, weight in ranked_lists:
        for rank, doc_id in enumerate(doc_ids, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda item: -item[1])[:limit]


def search_materials(
    root_dir: Path,
    query_text: str,
    limit: int = 6,
    max_total_chars: int = 6000,
    *,
    auto_sync: bool = False,
    mode: str | None = None,
) -> list[MaterialHit]:
    """Search indexed course materials using 'fast', 'balanced', or 'best' retrieval profile."""
    resolved_mode = get_search_mode(mode)
    root = root_dir.expanduser().resolve()
    db_path = db_path_for_dir(root)

    needs_build = auto_sync or not db_path.exists()
    if not needs_build:
        with sqlite3.connect(db_path) as conn:
            needs_build = not _has_current_schema(conn)

    if needs_build:
        db_path, _ = sync_index(root, build_vectors=(resolved_mode in ("balanced", "best")))

    candidate_k = max(limit * 4, 24)
    with sqlite3.connect(db_path) as conn:
        fts_scored = _run_fts_ranked_ids(conn, query_text, candidate_k)

        if resolved_mode == "fast":
            final_scored = fts_scored[:limit]
        elif resolved_mode == "balanced" and len(fts_scored) >= min(3, limit):
            final_scored = fts_scored[:limit]
        else:
            sem_scored = _run_semantic_ranked_ids(db_path, query_text, candidate_k)
            if not sem_scored:
                final_scored = fts_scored[:limit]
            elif not fts_scored:
                final_scored = sem_scored[:limit]
            else:
                fts_w, sem_w = (0.65, 0.35) if resolved_mode == "best" else (0.55, 0.45)
                final_scored = _weighted_rrf_ids(
                    [([r[0] for r in fts_scored], fts_w), ([r[0] for r in sem_scored], sem_w)],
                    limit=limit,
                )

        if not final_scored:
            return []

        id_list = [cid for cid, _ in final_scored]
        placeholders = ",".join("?" for _ in id_list)
        chunk_map = {
            row[0]: row[1:]
            for row in conn.execute(
                f"SELECT id, path, page_num, source_label, content FROM chunks WHERE id IN ({placeholders})",
                id_list,
            ).fetchall()
        }

    hits: list[MaterialHit] = []
    total_chars = 0
    for cid, score in final_scored:
        row = chunk_map.get(cid)
        if row is None:
            continue
        path_str, page_num, source_label, content = row
        if total_chars + len(content) > max_total_chars and hits:
            break
        hits.append(
            MaterialHit(
                file_path=Path(path_str),
                page_num=page_num,
                source_label=source_label,
                content=content,
                score=float(score),
            )
        )
        total_chars += len(content)

    return hits


def render_pdf_hit_images(
    hits: list[MaterialHit],
    out_dir: Path,
    max_images: int = 2,
) -> list[tuple[str, Path]]:
    """Render top matching PDF pages with visual layouts/diagrams to JPG images."""
    import pymupdf

    rendered: list[tuple[str, Path]] = []
    seen_pages: set[tuple[Path, int]] = set()

    for hit in hits:
        if len(rendered) >= max_images:
            break
        if hit.page_num is None or hit.file_path.suffix.lower() != ".pdf":
            continue
        key = (hit.file_path, hit.page_num)
        if key in seen_pages or not hit.file_path.exists():
            continue
        seen_pages.add(key)

        try:
            with pymupdf.open(hit.file_path) as doc:
                page = doc[hit.page_num - 1]
                has_visuals = len(page.get_images()) > 0 or len(page.get_drawings()) > 15
                if not has_visuals:
                    continue
                out_path = out_dir / f"quiz_ref_{len(rendered) + 1}.jpg"
                pix = page.get_pixmap(dpi=140)
                pix.save(str(out_path))
                rendered.append((hit.source_label, out_path))
        except Exception:
            continue

    return rendered
