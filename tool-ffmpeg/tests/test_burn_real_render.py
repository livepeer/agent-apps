"""ffmpeg-burn-subtitles draws real glyphs, in every script it is asked for.

The unit tests in test_tools.py mock ffmpeg, so they cannot see what is on the screen. Blank boxes ("tofu") are what
libass draws when the container has no font for a character, and they are identical for every character: so the
check is not "does it look right" but "do two different strings look different". A tofu render fails it, and so does
an empty one (compared with the same frame without captions).

Runs the real ffmpeg + libass, so it needs the container's fonts. REQUIRE_REAL_TOOLS=1 (set in CI) turns a missing
ffmpeg, subtitles filter or CJK font into a failure instead of a skip, so CI cannot pass by not testing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

from livepeer_tool_ffmpeg.tools import ffmpeg_burn_subtitles  # noqa: E402

REQUIRED = os.environ.get("REQUIRE_REAL_TOOLS") == "1"


def _missing(reason: str):
    if REQUIRED:
        pytest.fail(reason)
    pytest.skip(reason)


def _have_subtitles_filter() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    return " subtitles " in out


def _have_font(family: str) -> bool:
    if not shutil.which("fc-list"):
        return False
    return family in subprocess.run(["fc-list"], capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    if not _have_subtitles_filter():
        _missing("ffmpeg with the libass `subtitles` filter is not installed")
    path = tmp_path_factory.mktemp("clip") / "in.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202030:s=640x360:d=3", "-pix_fmt", "yuv420p", "-y", str(path)],
        check=True,
    )
    return path


def _band(video: Path, tmp: Path, at: float = 1.0) -> "np.ndarray":
    """The caption band (bottom quarter) of the frame at `at` seconds, as grey pixels."""
    png = tmp / "frame.png"
    subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1", "-y", str(png)], check=True)
    img = np.asarray(Image.open(png).convert("L"))
    return img[int(img.shape[0] * 0.75):, :]


def _burn_video(clip: Path, tmp: Path, text: str, **params) -> Path:
    work = tmp / "work"
    (work / "inputs").mkdir(parents=True)
    shutil.copy(clip, work / "inputs" / "v.mp4")
    with patch("livepeer_tool_ffmpeg.tools.sdk.fetch_inputs", return_value=[work / "inputs" / "v.mp4"]):
        ffmpeg_burn_subtitles(
            params={"source_url": "https://example.com/v.mp4", "cues": [{"start_sec": 0, "end_sec": 3, "text": text}], **params},
            work_dir=work,
            auth={},
        )
    return work / "out.mp4"


def _burn(clip: Path, tmp: Path, text: str) -> "np.ndarray":
    return _band(_burn_video(clip, tmp, text), tmp)


def _differs(a: "np.ndarray", b: "np.ndarray") -> bool:
    return a.shape != b.shape or int(np.abs(a.astype(int) - b.astype(int)).sum()) > 2000


def test_latin_caption_is_drawn(clip, tmp_path):
    base = _band(clip, tmp_path)
    assert _differs(_burn(clip, tmp_path / "a", "Hello world"), base), "an English caption left the frame unchanged"


def test_two_latin_strings_differ(clip, tmp_path):
    assert _differs(_burn(clip, tmp_path / "a", "Hello world"), _burn(clip, tmp_path / "b", "Good night"))


CJK = {
    "chinese": ("你好世界", "再见朋友"),
    "japanese": ("こんにちは", "さようなら"),
    "korean": ("안녕하세요", "감사합니다"),
}


@pytest.mark.parametrize("script", sorted(CJK))
def test_cjk_caption_draws_real_glyphs_not_boxes(clip, tmp_path, script):
    if not _have_font("Noto Sans CJK"):
        _missing("Noto Sans CJK is not installed; burned CJK captions would be blank boxes")
    first, second = CJK[script]
    base = _band(clip, tmp_path)
    a = _burn(clip, tmp_path / "a", first)
    b = _burn(clip, tmp_path / "b", second)
    assert _differs(a, base), f"{script}: the caption left the frame unchanged"
    # Tofu is the same box for every character, so two different strings of the same length would be pixel-identical.
    assert _differs(a, b), f"{script}: two different captions drew the same pixels (blank boxes)"


def test_mixed_latin_and_chinese_draws_both(clip, tmp_path):
    if not _have_font("Noto Sans CJK"):
        _missing("Noto Sans CJK is not installed")
    a = _burn(clip, tmp_path / "a", "Hello 你好")
    b = _burn(clip, tmp_path / "b", "Hello 再见")
    assert _differs(a, b), "the Chinese half of a mixed caption drew blank boxes"


def _ink(a: "np.ndarray", b: "np.ndarray") -> int:
    return int(np.abs(a.astype(int) - b.astype(int)).sum())


def test_fade_in_starts_faint_and_ends_drawn(clip, tmp_path):
    """fade_in_ms reaches the screen: early in the fade the caption is far fainter than the same caption without it."""
    plain = _burn_video(clip, tmp_path / "plain", "Hello world")
    faded = _burn_video(clip, tmp_path / "faded", "Hello world", fade_in_ms=2000)
    base_early, base_late = _band(clip, tmp_path, 0.2), _band(clip, tmp_path, 2.5)
    plain_early = _ink(_band(plain, tmp_path, 0.2), base_early)
    faded_early = _ink(_band(faded, tmp_path, 0.2), base_early)
    assert plain_early > 2000, "the plain caption was not drawn"
    assert faded_early * 3 < plain_early, f"no fade: {faded_early} of {plain_early} drawn 0.2 s into a 2 s fade"
    assert _differs(_band(faded, tmp_path, 2.5), base_late), "the faded caption never appeared"
