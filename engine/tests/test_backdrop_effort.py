"""The encoder may spend less on bare blurred backdrop, and nowhere else."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from engine import media
from engine.config import settings

LANDSCAPE = (1920, 1080)
SHORT = (1080, 1920)
# A 16:9 picture fitted to 9:16 covers rows 656 to 1264. One more row of blocks each side stays at full quality.
AROUND_PICTURE = [(0, 0, 1088, 640), (0, 1280, 1088, 640)]
SCRIM = r"Dialogue: 0,0:00:00.00,0:00:02.00,Scrim,,0,0,0,,{\p1\an7\pos(0,0)\1a&H80&\bord0\shad0}m 0 1421 l 1080 1421 1080 1920 0 1920{\p0}"
CAPTION = r"Dialogue: 5,0:00:00.50,0:00:00.90,Default,,0,0,0,,{\an5\pos(540,1500)}Gravity"


def script(folder: Path, *events: str) -> Path:
    path = folder / "clip.burn.ass"
    path.write_text("\n".join([
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Barlow,72,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,5,2,5,0,0,0,1",
        "Style: Scrim,Arial,20,&H00000000,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1", "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text", *events,
    ]) + "\n", encoding="utf-8")
    return path


def effort(folder: Path, *events: str, source=LANDSCAPE, target=SHORT, partial=False, **options) -> str:
    graph = media._source_layout_filter(*source, *target, centered_partial_fill=partial)
    return media._backdrop_effort_filter(graph, source, *target, 2.0, script(folder, *events) if events else None, settings, **options)


def regions(filters: str) -> list[tuple[int, int, int, int]]:
    return [tuple(int(value) for value in match) for match in re.findall(rf"addroi=(\d+):(\d+):(\d+):(\d+):qoffset={media.BACKDROP_QP_OFFSET}/51", filters)]


def touches(region: tuple[int, int, int, int], x0: float, y0: float, x1: float, y1: float) -> bool:
    x, y, width, height = region
    return x < x1 and x + width > x0 and y < y1 and y + height > y0


def test_the_picture_keeps_full_quality_and_the_scrim_counts_as_backdrop(tmp_path: Path) -> None:
    assert regions(effort(tmp_path)) == regions(effort(tmp_path, SCRIM)) == AROUND_PICTURE


def test_captions_keep_full_quality(tmp_path: Path) -> None:
    found = regions(effort(tmp_path, SCRIM, CAPTION))
    script(tmp_path, CAPTION)
    frame = subprocess.run([
        settings.ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "color=0x808080:s=1080x1920:r=10:d=1", "-vf", "subtitles=clip.burn.ass",
        "-ss", "0.7", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ], cwd=tmp_path, capture_output=True, check=True).stdout
    canvas = frame[:1]
    drawn = [y for y in range(1920) if frame[y * 1080:(y + 1) * 1080].strip(canvas)]
    assert len(drawn) > 40, "the caption was not rendered"
    for x, y, width, height in found:
        for row in range(y, min(1920, y + height)):
            assert not frame[row * 1080 + x:row * 1080 + min(1080, x + width)].strip(canvas), f"a caption pixel lost quality in row {row}"
    middle = drawn[len(drawn) // 2]
    assert any(touches(region, 0, middle, 100, middle + 1) for region in found), "the backdrop beside a caption is still backdrop"
    assert not any(touches(region, 0, 656, 1080, 1264) for region in found)
    assert not list(tmp_path.glob("*.mask.ass"))


@pytest.mark.parametrize("start", [21, 24, 91, 137])
def test_a_caption_too_brief_for_most_frames_keeps_full_quality(tmp_path: Path, start: int) -> None:
    brief = rf"Dialogue: 5,0:00:0{start // 100}.{start % 100:02},0:00:0{(start + 5) // 100}.{(start + 5) % 100:02},Default,,0,0,0,,{{\an5\pos(540,1500)}}Gravity"
    found = regions(effort(tmp_path, brief))
    assert found and not any(touches(region, 520, 1490, 560, 1510) for region in found)


def test_emoji_and_library_media_keep_full_quality(tmp_path: Path) -> None:
    found = regions(effort(tmp_path, boxes=[(500, 1400, 96, 96)]))
    assert found and not any(touches(region, 500, 1400, 596, 1496) for region in found)


def test_the_subscribe_button_keeps_full_quality_only_while_it_is_shown(tmp_path: Path) -> None:
    before, during = effort(tmp_path, subscribe_animations=[(1, 6.0, 4.0, 970, 342)]).split("sidedata=mode=delete:type=REGIONS_OF_INTEREST:")
    assert during.startswith("enable='between(t,5.950,10.050)'")
    button = (55, 153, 1025, 496)
    assert any(touches(region, *button) for region in regions(before))
    assert not any(touches(region, *button) for region in regions(during))


@pytest.mark.parametrize(("source", "target", "partial", "expected"), [
    ((1080, 1920), (1920, 1080), False, [(0, 0, 640, 1088), (1280, 0, 640, 1088)]),  # portrait in landscape: side bars
    ((1920, 1080), (1080, 1920), True, [(0, 0, 1088, 224), (0, 1696, 1088, 224)]),  # three-quarter fill
    ((1080, 1920), (1080, 1920), False, []),  # no backdrop at all
])
def test_every_layout_marks_only_its_own_backdrop(tmp_path: Path, source, target, partial, expected) -> None:
    assert regions(effort(tmp_path, source=source, target=target, partial=partial)) == expected


@pytest.mark.parametrize("extra", ["noise=alls=3:allf=t+u", "zoompan=z=1.05"])
def test_grain_and_punch_ins_are_left_alone(extra: str) -> None:
    graph = f"{media._source_layout_filter(*LANDSCAPE, *SHORT)},{extra}"
    assert media._backdrop_effort_filter(graph, LANDSCAPE, *SHORT, 2.0, None, settings) == ""


def test_an_unreadable_script_keeps_full_quality_everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media.subprocess, "run", lambda command, **_: subprocess.CompletedProcess(command, 1, b"", b"no"))
    assert effort(tmp_path, CAPTION) == ""


def test_a_rendered_short_is_smaller_with_the_picture_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.mp4"
    subprocess.run([
        settings.ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=15:d=1.2,noise=alls=3:allf=t", "-f", "lavfi", "-i", "sine=d=1.2",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-c:a", "aac", "-shortest", str(source),
    ], check=True)
    commands: list[list[str]] = []
    run = media.run
    monkeypatch.setattr(media, "run", lambda command, **options: (commands.append(command), run(command, **options))[1])
    offset_in_use, outputs = media.BACKDROP_QP_OFFSET, {}
    for offset in (0, offset_in_use):
        monkeypatch.setattr(media, "BACKDROP_QP_OFFSET", offset)
        outputs[offset] = tmp_path / str(offset) / "clip.mp4"
        media.render_fast_clip(source, outputs[offset], start=0, end=1, aspect="9:16", settings=settings, words=[], creator_credit="Source: Test")
        encode = next(command for command in reversed(commands) if "-crf" in command)
        assert encode[encode.index("-preset") + 1] == "slow" and encode[encode.index("-crf") + 1] == "18"
    even, reduced = outputs[0], outputs[offset_in_use]
    assert reduced.stat().st_size < even.stat().st_size * 0.98
    level = subprocess.run([settings.ffprobe, "-v", "error", "-select_streams", "v", "-show_entries", "stream=level", "-of", "csv=p=0", str(reduced)], capture_output=True, text=True, check=True).stdout
    assert int(level) <= 42, "a Full HD clip above level 4.2 is refused by some phones, TVs and upload services"

    def fidelity(clip: Path) -> float:
        fitted = "scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,crop=1080:592:0:8"
        result = subprocess.run([
            settings.ffmpeg, "-hide_banner", "-i", str(clip), "-i", str(source), "-t", "1", "-lavfi",
            f"[0:v]crop=1080:592:0:664[a];[1:v]{fitted}[b];[a][b]psnr", "-f", "null", "-",
        ], capture_output=True, text=True, check=True)
        return float(re.search(r"PSNR y:([\d.]+)", result.stderr)[1])

    assert fidelity(reduced) > fidelity(even) - 0.1
