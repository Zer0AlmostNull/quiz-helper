"""Unified Markdown extraction, preprocessing, and syntax/table/semantic-aware chunking."""

from __future__ import annotations

import functools
import math
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

OcrCallback = Callable[[bytes], str]

_PAGE_NUM_RE = re.compile(
    r"^\s*(?:str(?:ona)?\.?\s*|page\s*)?(?:\d+\s*(?:/\s*\d+)?|\[\s*\d+\s*\]|-\s*\d+\s*-)\s*$",
    re.IGNORECASE,
)
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_PUA_BULLET_RE = re.compile(r"^([ \t]*)[\uf0d8\uf0b7\uf0a7\u2022]\s*", re.MULTILINE)
_DEHYPHEN_RE = re.compile(r"([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż])-\n([a-ząćęłńóśźż])")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\ufeff\ufffd]")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_WORD_RE = re.compile(r"[0-9A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż_]{2,}")

_ABBREVIATIONS = {
    "np", "tj", "tzn", "m.in", "itp", "itd", "dr", "prof", "str", "pkt",
    "art", "rys", "tab", "nr", "ok", "wg", "dot", "ul", "al", "pl",
    "e.g", "i.e", "vs", "etc", "fig", "vol", "no", "pp",
}


@dataclass
class PageMarkdown:
    page_num: int | None
    label_prefix: str
    markdown: str


@dataclass
class TextChunk:
    page_num: int | None
    source_label: str
    content: str
    is_table: bool = False


# ---------------------------------------------------------------------------
# Stage 1: Unified Extraction to Page/Slide-Indexed Markdown
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _get_rapidocr_engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR()


def _default_non_darwin_ocr(image_bytes: bytes) -> str:
    """Fallback OCR via rapidocr-onnxruntime when not running on macOS."""
    try:
        engine = _get_rapidocr_engine()
    except ImportError:
        return ""
    result, _ = engine(image_bytes)
    if not result:
        return ""
    return "\n".join(str(item[1]) for item in result if len(item) > 1 and item[1]).strip()


def _page_needs_ocr(page, extracted_text: str) -> bool:
    """Trigger OCR on scanned pages or diagram slides with large embedded images."""
    stripped_len = len(extracted_text.strip())
    if stripped_len >= 50:
        return False
    images = page.get_images(full=True)
    if not images:
        return False
    if stripped_len < 20:
        return True
    page_area = abs(page.rect.width * page.rect.height) or 1.0
    for img in images:
        xref = img[0]
        for rect in page.get_image_rects(xref):
            if abs(rect.width * rect.height) / page_area >= 0.35:
                return True
    return False


def _extract_pdf_pages(
    path: Path,
    rel_path: str,
    ocr_fn: OcrCallback | None,
) -> list[PageMarkdown]:
    import pymupdf
    import pymupdf4llm

    raw_chunks = pymupdf4llm.to_markdown(str(path), page_chunks=True, use_ocr=False)
    pages: list[PageMarkdown] = []
    ocr_runner = ocr_fn or _default_non_darwin_ocr

    with pymupdf.open(path) as doc:
        for idx, chunk_dict in enumerate(raw_chunks, start=1):
            md_text = (chunk_dict.get("text") or "").strip()
            page_idx = int(chunk_dict.get("metadata", {}).get("page", idx - 1))
            if 0 <= page_idx < len(doc) and _page_needs_ocr(doc[page_idx], md_text):
                try:
                    pix = doc[page_idx].get_pixmap(dpi=150)
                    ocr_text = ocr_runner(pix.tobytes("png")).strip()
                    if ocr_text:
                        md_text = f"{md_text}\n\n{ocr_text}".strip() if md_text else ocr_text
                except Exception:
                    pass
            if md_text:
                pages.append(PageMarkdown(page_num=idx, label_prefix=f"{rel_path} (str. {idx})", markdown=md_text))
    return pages


def _pptx_table_to_markdown(table) -> str:
    rows: list[list[str]] = []
    for row in table.rows:
        cells = [re.sub(r"\s+", " ", cell.text.strip()).replace("|", "\\|") for cell in row.cells]
        if any(cells):
            rows.append(cells)
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return "\n".join([header, sep, *body])


def _iter_pptx_shape_markdown(shape, title_shape) -> list[str]:
    blocks: list[str] = []
    if getattr(shape, "has_table", False):
        table_md = _pptx_table_to_markdown(shape.table)
        if table_md:
            blocks.append(table_md)
        return blocks
    if getattr(shape, "has_text_frame", False):
        txt = shape.text_frame.text.strip()
        if txt:
            if title_shape is not None and shape == title_shape:
                blocks.append(f"## {txt}")
            else:
                blocks.append(txt)
    if hasattr(shape, "shapes"):
        for sub in shape.shapes:
            blocks.extend(_iter_pptx_shape_markdown(sub, title_shape))
    return blocks


def _extract_pptx_pages(path: Path, rel_path: str) -> list[PageMarkdown]:
    from pptx import Presentation

    prs = Presentation(str(path))
    pages: list[PageMarkdown] = []
    for idx, slide in enumerate(prs.slides, start=1):
        title_shape = getattr(slide.shapes, "title", None)
        blocks: list[str] = []
        for shape in slide.shapes:
            blocks.extend(_iter_pptx_shape_markdown(shape, title_shape))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                blocks.append(f"> Notatki: {notes}")
        md_text = "\n\n".join(blocks).strip()
        if md_text:
            pages.append(PageMarkdown(page_num=idx, label_prefix=f"{rel_path} (slajd {idx})", markdown=md_text))
    return pages


def _extract_office_markitdown(path: Path, rel_path: str) -> list[PageMarkdown]:
    ext = path.suffix.lower()
    if ext == ".doc":
        textutil_bin = shutil.which("textutil") or "/usr/bin/textutil"
        if Path(textutil_bin).exists():
            proc = subprocess.run(
                [textutil_bin, "-convert", "txt", "-stdout", str(path)],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return [PageMarkdown(page_num=None, label_prefix=rel_path, markdown=proc.stdout.strip())]
        soffice_bin = shutil.which("soffice")
        if soffice_bin:
            proc = subprocess.run(
                [soffice_bin, "--headless", "--cat", str(path)],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return [PageMarkdown(page_num=None, label_prefix=rel_path, markdown=proc.stdout.strip())]
        return []

    from markitdown import MarkItDown

    result = MarkItDown().convert(str(path))
    text = (result.text_content or "").strip()
    if not text:
        return []
    return [PageMarkdown(page_num=None, label_prefix=rel_path, markdown=text)]


def extract_pages_to_markdown(
    path: Path,
    root_dir: Path,
    ocr_fn: OcrCallback | None = None,
) -> list[PageMarkdown]:
    """Convert any supported document into page/slide-indexed Markdown."""
    rel_path = str(path.relative_to(root_dir))
    ext = path.suffix.lower()
    if ext == ".pdf":
        return _extract_pdf_pages(path, rel_path, ocr_fn)
    if ext == ".pptx":
        return _extract_pptx_pages(path, rel_path)
    if ext in {".docx", ".doc", ".xlsx", ".html", ".htm"}:
        return _extract_office_markitdown(path, rel_path)
    if ext in {".md", ".txt"}:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        return [PageMarkdown(page_num=None, label_prefix=rel_path, markdown=raw)] if raw else []
    return []


# ---------------------------------------------------------------------------
# Stage 2: Preprocessing (Noise, Boilerplate, Markdown Table Normalization)
# ---------------------------------------------------------------------------


def clean_noise_characters(text: str) -> str:
    """Remove control/zero-width noise, normalize PUA bullets, and fix hyphenation."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_CHARS_RE.sub("", cleaned)
    cleaned = _PUA_BULLET_RE.sub(r"\1- ", cleaned)
    cleaned = _DEHYPHEN_RE.sub(r"\1\2", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _is_pipe_table_line(line: str) -> bool:
    s = line.strip()
    return s.startswith("|") and s.endswith("|") and len(s) >= 2


def _is_separator_row(line: str) -> bool:
    s = line.strip().strip("|").strip()
    if not s:
        return False
    return all(re.fullmatch(r":?-{2,}:?", part.strip()) is not None for part in s.split("|"))


def _split_pipe_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def normalize_markdown_tables(text: str) -> str:
    """Clean <br> tags, padding, and empty decorative rows in Markdown pipe tables."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if _is_pipe_table_line(lines[i]):
            tbl_lines: list[str] = []
            while i < len(lines) and _is_pipe_table_line(lines[i]):
                tbl_lines.append(lines[i])
                i += 1
            out.extend(_clean_table_block(tbl_lines))
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _clean_table_block(tbl_lines: list[str]) -> list[str]:
    parsed_rows: list[list[str]] = []
    sep_idx: int | None = None

    for raw_line in tbl_lines:
        if _is_separator_row(raw_line):
            if sep_idx is None and parsed_rows:
                sep_idx = len(parsed_rows)
            continue
        cells = [_BR_TAG_RE.sub(" ", c) for c in _split_pipe_cells(raw_line)]
        cells = [re.sub(r"\s+", " ", c).strip() for c in cells]
        if any(cells):
            parsed_rows.append(cells)

    if not parsed_rows:
        return []

    col_count = max(len(r) for r in parsed_rows)
    norm_rows = [r + [""] * (col_count - len(r)) for r in parsed_rows]
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return [header, sep, *body]


def _boilerplate_key(line: str) -> str:
    s = line.strip()
    if not s or len(s) > 60 or _HEADING_RE.match(s) or _is_pipe_table_line(s):
        return ""
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", s)).lower()


def remove_repeating_boilerplate(
    pages: list[PageMarkdown],
    min_ratio: float = 0.4,
) -> list[PageMarkdown]:
    """Strip standalone page numbers and top/bottom lines repeating across >=40% of pages."""
    if not pages:
        return []

    top_counts: Counter[str] = Counter()
    bot_counts: Counter[str] = Counter()
    page_lines_list: list[list[str]] = []

    for page in pages:
        lines = [ln for ln in page.markdown.splitlines() if not _PAGE_NUM_RE.match(ln)]
        page_lines_list.append(lines)
        non_empty = [ln for ln in lines if ln.strip()]
        if non_empty:
            top_key = _boilerplate_key(non_empty[0])
            if top_key:
                top_counts[top_key] += 1
            bot_key = _boilerplate_key(non_empty[-1])
            if bot_key:
                bot_counts[bot_key] += 1

    threshold = max(3, math.ceil(len(pages) * min_ratio)) if len(pages) >= 3 else len(pages) + 1
    top_boiler = {k for k, v in top_counts.items() if v >= threshold}
    bot_boiler = {k for k, v in bot_counts.items() if v >= threshold}

    cleaned_pages: list[PageMarkdown] = []
    for page, lines in zip(pages, page_lines_list):
        kept: list[str] = []
        non_empty_indices = [idx for idx, ln in enumerate(lines) if ln.strip()]
        first_idx = non_empty_indices[0] if non_empty_indices else -1
        last_idx = non_empty_indices[-1] if non_empty_indices else -1
        for idx, ln in enumerate(lines):
            key = _boilerplate_key(ln)
            if idx == first_idx and key in top_boiler:
                continue
            if idx == last_idx and key in bot_boiler:
                continue
            kept.append(ln)
        md = re.sub(r"\n{3,}", "\n\n", "\n".join(kept).strip())
        if md:
            cleaned_pages.append(
                PageMarkdown(page_num=page.page_num, label_prefix=page.label_prefix, markdown=md)
            )
    return cleaned_pages


def preprocess_pages(pages: list[PageMarkdown]) -> list[PageMarkdown]:
    """Run character cleanup, table normalization, and boilerplate removal."""
    normalized = [
        PageMarkdown(
            page_num=p.page_num,
            label_prefix=p.label_prefix,
            markdown=normalize_markdown_tables(clean_noise_characters(p.markdown)),
        )
        for p in pages
    ]
    return remove_repeating_boilerplate(normalized)


# ---------------------------------------------------------------------------
# Stage 3: Syntax-, Table-, & Semantic-Aware Chunking
# ---------------------------------------------------------------------------


def _parse_blocks(markdown: str) -> list[tuple[str, str]]:
    """Split Markdown into ('heading' | 'table' | 'prose', text) blocks."""
    lines = markdown.splitlines()
    blocks: list[tuple[str, str]] = []
    prose_buf: list[str] = []
    i = 0

    def flush_prose() -> None:
        nonlocal prose_buf
        text = "\n".join(prose_buf).strip()
        if text:
            for para in re.split(r"\n{2,}", text):
                p = para.strip()
                if p:
                    blocks.append(("prose", p))
        prose_buf = []

    while i < len(lines):
        line = lines[i]
        if _HEADING_RE.match(line.strip()):
            flush_prose()
            blocks.append(("heading", line.strip()))
            i += 1
        elif _is_pipe_table_line(line):
            flush_prose()
            tbl_lines: list[str] = []
            while i < len(lines) and _is_pipe_table_line(lines[i]):
                tbl_lines.append(lines[i])
                i += 1
            blocks.append(("table", "\n".join(tbl_lines)))
        else:
            prose_buf.append(line)
            i += 1

    flush_prose()
    return blocks


def _split_table_chunk(
    table_md: str,
    heading: str | None,
    max_chars: int,
    hard_max: int,
) -> list[str]:
    """Keep tables intact when possible; split oversized tables by row with repeated headers."""
    prefix = f"{heading}\n\n" if heading else ""
    full = f"{prefix}{table_md}".strip()
    if len(full) <= hard_max:
        return [full]

    lines = [ln for ln in table_md.splitlines() if ln.strip()]
    if len(lines) <= 2:
        return [full]

    header_block = f"{prefix}{lines[0]}\n{lines[1]}"
    data_rows = lines[2:]
    chunks: list[str] = []
    cur_rows: list[str] = []
    cur_len = len(header_block)

    for row in data_rows:
        added_len = 1 + len(row)
        if cur_rows and cur_len + added_len > max_chars:
            chunks.append(header_block + "\n" + "\n".join(cur_rows))
            cur_rows = [row]
            cur_len = len(header_block) + added_len
        else:
            cur_rows.append(row)
            cur_len += added_len

    if cur_rows:
        chunks.append(header_block + "\n" + "\n".join(cur_rows))
    return chunks


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences while respecting Polish/English abbreviations & decimals."""
    if not text.strip():
        return []
    sentences: list[str] = []
    start = 0
    for match in re.finditer(r"([.!?…]+)(\s+)(?=[A-ZĄĆĘŁŃÓŚŹŻ0-9„\"(\[-])", text):
        end_punct = match.end(1)
        punct = match.group(1)
        if punct == ".":
            before = text[start:end_punct - 1]
            token_match = re.search(r"([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż0-9.]+)$", before)
            if token_match:
                tok = token_match.group(1).lower()
                if tok in _ABBREVIATIONS or tok.isdigit():
                    continue
        sent = text[start:end_punct].strip()
        if sent:
            sentences.append(sent)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _split_oversized_sentence(sentence: str, max_chars: int) -> list[str]:
    """Last-resort word/clause split only when a single sentence exceeds hard_max (+10%)."""
    parts: list[str] = []
    cur = sentence.strip()
    while len(cur) > max_chars:
        cut = cur.rfind(" ", max_chars // 2, max_chars)
        if cut <= 0:
            cut = max_chars
        parts.append(cur[:cut].strip())
        cur = cur[cut:].strip()
    if cur:
        parts.append(cur)
    return parts


def _tfidf_adjacent_similarities(paragraphs: list[str]) -> list[float]:
    """Compute lightweight TF-IDF cosine similarity between consecutive paragraphs."""
    if len(paragraphs) < 2:
        return []
    tokenized = [
        [w.lower() for w in _WORD_RE.findall(p)]
        for p in paragraphs
    ]
    df: Counter[str] = Counter()
    for toks in tokenized:
        df.update(set(toks))

    n_docs = len(tokenized)
    vectors: list[dict[str, float]] = []
    for toks in tokenized:
        tf = Counter(toks)
        vec = {
            w: (1.0 + math.log(cnt)) * math.log((n_docs + 1) / (df[w] + 1))
            for w, cnt in tf.items()
        }
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        vectors.append({w: v / norm for w, v in vec.items()})

    sims: list[float] = []
    for idx in range(len(vectors) - 1):
        a, b = vectors[idx], vectors[idx + 1]
        if len(a) > len(b):
            a, b = b, a
        sims.append(sum(val * b.get(k, 0.0) for k, val in a.items()))
    return sims


def _trailing_overlap(sents: list[str], overlap_chars: int) -> list[str]:
    overlap_sents: list[str] = []
    ov_len = 0
    for prev_s in reversed(sents):
        clean_s = prev_s.strip()
        if not clean_s:
            continue
        if ov_len + len(clean_s) > overlap_chars and overlap_sents:
            break
        overlap_sents.insert(0, clean_s)
        ov_len += len(clean_s) + 1
        if len(overlap_sents) >= 2:
            break
    return overlap_sents


def _chunk_prose_group(
    paragraphs: list[str],
    heading: str | None,
    max_chars: int,
    hard_max: int,
    overlap_chars: int,
) -> list[str]:
    """Syntax-aware sentence packing with +10% ceiling and sentence-level overlap."""
    if not paragraphs:
        return []

    sims = _tfidf_adjacent_similarities(paragraphs)
    semantic_groups: list[list[str]] = [[paragraphs[0]]]
    cur_group_len = len(paragraphs[0])

    for idx in range(1, len(paragraphs)):
        para = paragraphs[idx]
        sim = sims[idx - 1]
        # Split into a new semantic group on low lexical coherence once buffer is substantial
        if sim < 0.08 and cur_group_len >= 250:
            semantic_groups.append([para])
            cur_group_len = len(para)
        else:
            semantic_groups[-1].append(para)
            cur_group_len += 2 + len(para)

    prefix = f"{heading}\n\n" if heading else ""
    chunks: list[str] = []

    for group in semantic_groups:
        unit_sentences: list[str] = []
        for p_idx, para in enumerate(group):
            sents = _split_sentences(para)
            for s_idx, sent in enumerate(sents):
                if len(sent) > hard_max:
                    unit_sentences.extend(_split_oversized_sentence(sent, max_chars))
                else:
                    unit_sentences.append(sent)
            if p_idx < len(group) - 1 and unit_sentences:
                unit_sentences[-1] = unit_sentences[-1] + "\n"

        cur_sents: list[str] = []
        cur_len = len(prefix)

        for sent in unit_sentences:
            sep_len = 1 if cur_sents else 0
            cand_len = cur_len + sep_len + len(sent)
            should_flush = cur_sents and (
                cand_len > hard_max
                or (cand_len > max_chars and cur_len >= int(max_chars * 0.75))
            )
            if should_flush:
                chunks.append((prefix + " ".join(cur_sents).replace("\n ", "\n\n")).strip())
                overlap_sents = _trailing_overlap(cur_sents, overlap_chars)
                cur_sents = [*overlap_sents, sent]
                cur_len = len(prefix) + sum(len(s) + 1 for s in cur_sents)
            else:
                cur_sents.append(sent)
                cur_len = cand_len

        if cur_sents:
            chunks.append((prefix + " ".join(cur_sents).replace("\n ", "\n\n")).strip())

    return [c for c in chunks if c]


def chunk_markdown_pages(
    pages: list[PageMarkdown],
    max_chars: int = 1600,
    overlap_chars: int = 200,
) -> list[TextChunk]:
    """Chunk preprocessed Markdown pages with table isolation and syntax/semantic boundaries."""
    hard_max = int(max_chars * 1.1)
    all_chunks: list[TextChunk] = []

    for page in pages:
        blocks = _parse_blocks(page.markdown)
        page_items: list[tuple[str, bool]] = []
        active_heading: str | None = None
        pending_heading: str | None = None
        prose_buf: list[str] = []

        def flush_prose(heading_for_prose: str | None) -> None:
            nonlocal prose_buf
            if not prose_buf:
                return
            for ch in _chunk_prose_group(prose_buf, heading_for_prose, max_chars, hard_max, overlap_chars):
                page_items.append((ch, False))
            prose_buf = []

        for b_type, b_text in blocks:
            if b_type == "heading":
                flush_prose(active_heading)
                active_heading = b_text
                pending_heading = b_text
            elif b_type == "table":
                flush_prose(active_heading)
                # Fold pending_heading directly into the table chunk to avoid tiny heading-only chunks
                tbl_heading = pending_heading or active_heading
                pending_heading = None
                for ch in _split_table_chunk(b_text, tbl_heading, max_chars, hard_max):
                    page_items.append((ch, True))
            else:
                pending_heading = None
                prose_buf.append(b_text)

        flush_prose(active_heading)
        if pending_heading and not page_items:
            page_items.append((pending_heading, False))

        total_items = len(page_items)
        for idx, (content, is_table) in enumerate(page_items, start=1):
            suffix = f", cz. {idx}" if total_items > 1 else ""
            tbl_tag = " [tabela]" if is_table else ""
            if page.page_num is not None and page.label_prefix.endswith(")"):
                # Insert ", cz. N" inside "(str. X)" or "(slajd X)" to preserve source_label convention
                base = page.label_prefix[:-1] + f"{suffix}){tbl_tag}"
            else:
                base = f"{page.label_prefix}{f' (cz. {idx})' if total_items > 1 else ''}{tbl_tag}"
            all_chunks.append(
                TextChunk(
                    page_num=page.page_num,
                    source_label=base,
                    content=content,
                    is_table=is_table,
                )
            )

    return all_chunks


def extract_and_chunk_file(
    path: Path,
    root_dir: Path,
    ocr_fn: OcrCallback | None = None,
    max_chars: int = 1600,
    overlap_chars: int = 200,
) -> list[TextChunk]:
    """Full pipeline: extract to Markdown -> preprocess -> syntax/table/semantic chunk."""
    pages = extract_pages_to_markdown(path, root_dir, ocr_fn=ocr_fn)
    if not pages:
        return []
    preprocessed = preprocess_pages(pages)
    return chunk_markdown_pages(preprocessed, max_chars=max_chars, overlap_chars=overlap_chars)
