"""Unit tests for Linux adapters (badge rendering, screenshot command/crop, OCR fallback)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from PIL import Image

from quiz_helper.cli.ask import _crop_and_save_jpg, _linux_screenshot_command, capture_screenshot
from quiz_helper.pipeline.index import ocr_image_path
from quiz_helper.ui.tray_linux import format_badge_text, render_badge_image


def test_format_badge_text_mappings_and_truncation() -> None:
    assert format_badge_text("?") == "-2"
    assert format_badge_text("…") == "-1"
    assert format_badge_text("!") == "!"
    assert format_badge_text("1, 3") == "1, 3"
    assert format_badge_text("longanswer") == "long…"


def test_render_badge_image_returns_rgba_image() -> None:
    img = render_badge_image("?", size=64)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"
    # Ensure non-empty pixels were drawn
    assert img.getbbox() is not None


def test_linux_screenshot_command_prefers_spectacle() -> None:
    target = Path("/tmp/shot.png")
    with patch("quiz_helper.cli.ask.shutil.which", side_effect=lambda name: "/usr/bin/spectacle" if name == "spectacle" else None):
        cmd = _linux_screenshot_command(target)
    assert cmd == ["spectacle", "-b", "-n", "-o", str(target)]


def test_crop_and_save_jpg_crops_region(tmp_path: Path) -> None:
    src = tmp_path / "raw.png"
    dst = tmp_path / "out.jpg"
    Image.new("RGB", (200, 100), color=(10, 20, 30)).save(src)

    _crop_and_save_jpg(src, dst, "10,20,50,40")
    with Image.open(dst) as cropped:
        assert cropped.size == (50, 40)


def test_capture_screenshot_linux_cleans_temp_png(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("quiz_helper.cli.ask.sys.platform", "linux")
    monkeypatch.delenv("SCREEN_REGION", raising=False)
    out = tmp_path / "shot.jpg"

    def fake_run(cmd, check=True):
        # Last arg is raw_png path
        raw_path = Path(cmd[-1])
        Image.new("RGB", (32, 32), color=(255, 0, 0)).save(raw_path)

    with (
        patch("quiz_helper.cli.ask.shutil.which", side_effect=lambda name: "/usr/bin/spectacle" if name == "spectacle" else None),
        patch("quiz_helper.cli.ask.subprocess.run", side_effect=fake_run),
    ):
        capture_screenshot(out)

    assert out.exists()
    assert not out.with_suffix(".raw.png").exists()


def test_ocr_image_path_uses_non_darwin_fallback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("quiz_helper.pipeline.index.sys.platform", "linux")
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(b"fake-png-bytes")

    with patch("quiz_helper.pipeline.markdown._default_non_darwin_ocr", return_value="ocr result") as mock_ocr:
        text = ocr_image_path(img_path)

    assert text == "ocr result"
    mock_ocr.assert_called_once_with(b"fake-png-bytes")
