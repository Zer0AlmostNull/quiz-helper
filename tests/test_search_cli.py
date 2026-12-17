"""Unit tests for the standalone quiz-search CLI and ask.py search hint."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from quiz_helper.cli.ask import _search_cli_command
from quiz_helper.cli.search import main, parse_args
from quiz_helper.pipeline.index import MaterialHit


def test_parse_args_defaults_and_flags() -> None:
    args = parse_args(["algorytm", "--dir", "/tmp/mats", "--limit", "4", "--mode", "best", "--render-pdf"])
    assert args.query == "algorytm"
    assert args.materials_dir == "/tmp/mats"
    assert args.limit == 4
    assert args.mode == "best"
    assert args.render_pdf is True


def test_search_cli_returns_error_when_no_materials_dir(capsys) -> None:
    with patch("quiz_helper.cli.search.resolve_materials_dir", return_value=None):
        code = main(["test"])
    assert code == 1
    assert "Brak aktywnego" in capsys.readouterr().err


def test_search_cli_prints_hits_for_explicit_dir(tmp_path: Path, capsys) -> None:
    hits = [
        MaterialHit(
            file_path=tmp_path / "wyklad.pdf",
            page_num=3,
            source_label="wyklad.pdf (str. 3)",
            content="Złożoność Dijkstry z kopcem binarnym wynosi O((V + E) log V).",
            score=0.9123,
        )
    ]
    with patch("quiz_helper.cli.search.search_materials", return_value=hits) as mock_search:
        code = main(["Dijkstra", "--dir", str(tmp_path), "--limit", "3", "--mode", "fast"])

    assert code == 0
    out = capsys.readouterr().out
    assert "wyklad.pdf (str. 3)" in out
    assert "0.9123" in out
    assert "O((V + E) log V)" in out
    mock_search.assert_called_once_with(
        tmp_path,
        "Dijkstra",
        limit=3,
        max_total_chars=6000,
        auto_sync=False,
        mode="fast",
    )


def test_search_cli_command_pins_dir_namespace() -> None:
    cmd = _search_cli_command(Path("/home/user/Moje Materialy"))
    assert "--dir '/home/user/Moje Materialy'" in cmd
    assert "quiz-search" in cmd or "quiz_helper.cli.search" in cmd
