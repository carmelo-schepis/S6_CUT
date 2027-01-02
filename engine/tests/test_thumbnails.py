from __future__ import annotations

import asyncio
import math
import shutil
import subprocess
from pathlib import Path
import pytest

from engine import thumbnails


@pytest.fixture(autouse=True)
def clear_inflight_tasks():
    thumbnails._flights.clear()
    yield
    thumbnails._flights.clear()


def test_thumbnail_extraction_is_real_jpeg_and_reuses_cache(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("real FFmpeg thumbnail extraction requires ffmpeg")
    source = tmp_path / "portrait.mp4"
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
        "color=c=0xD02020:s=360x640:r=24:d=1.2", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source),
    ], check=True)
    relative_source = "blobs/source.mp4"
    source_path = tmp_path / relative_source
    source_path.parent.mkdir(parents=True)
    source.replace(source_path)

    target = asyncio.run(thumbnails.get_thumbnail(tmp_path, "a" * 64, relative_source, 1.2, ffmpeg))
    assert target.is_file()
    image = target.read_bytes()
    assert image[:2] == b"\xff\xd8"
    assert len(image) >= 4
    first_mtime = target.stat().st_mtime_ns
    again = asyncio.run(thumbnails.get_thumbnail(tmp_path, "a" * 64, relative_source, 1.2, ffmpeg))
    assert again == target
    assert again.stat().st_mtime_ns == first_mtime
    assert not list(target.parent.glob("*.tmp.jpg"))


@pytest.mark.parametrize("video,commands", [
    ("color=c=0xD02020:s=360x640:r=24:d=10", 1),
    ("color=c=black:s=360x640:r=24:d=1,tpad=stop_duration=9:stop_mode=add:color=0xD02020", 2),
    ("color=c=0x080808:s=360x640:r=24:d=10", 5),
], ids=["bright", "black intro", "dark throughout"])
def test_thumbnail_starts_ffmpeg_only_until_it_has_a_visible_frame(tmp_path: Path, monkeypatch, video: str, commands: int) -> None:
    """Each start opens and decodes the source again, so a normal clip gets one."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("real FFmpeg thumbnail extraction requires ffmpeg")
    source = tmp_path / "source.mp4"
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", video, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)], check=True)
    started: list[tuple[str, ...]] = []
    create_process = asyncio.create_subprocess_exec

    async def counted(*command, **kwargs):
        started.append(command)
        return await create_process(*command, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", counted)
    target = asyncio.run(thumbnails._extract(source, tmp_path / "cache" / "still.jpg", 10, ffmpeg))

    assert len(started) == commands
    # The still is the frame at the chosen point, exactly as a separate extraction writes it.
    point = started[-1][started[-1].index("-ss") + 1]
    alone = tmp_path / "alone.jpg"
    subprocess.run([
        ffmpeg, "-loglevel", "error", "-ss", point, "-i", str(source), "-an", "-frames:v", "1", "-vf",
        "scale=480:270:force_original_aspect_ratio=decrease,pad=480:270:(ow-iw)/2:(oh-ih)/2:color=black,format=yuvj420p",
        "-q:v", "4", "-y", str(alone),
    ], check=True)
    assert target.read_bytes() == alone.read_bytes()
    assert not list(target.parent.glob("*.tmp.jpg"))


def test_extraction_publishes_only_complete_temp_file(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "cache" / "still.jpg"
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    observations: list[bool] = []

    class FakeProcess:
        returncode = 0

        def __init__(self, command):
            self.command = command

        async def communicate(self):
            return b"\x80", b""

        async def wait(self):
            temporary = Path(self.command[-1])
            temporary.write_bytes(b"\xff\xd8" + b"complete-frame" * 100)
            observations.append(target.exists())
            return 0

    captured: list[tuple[str, ...]] = []

    async def create_process(*command, **_kwargs):
        captured.append(command)
        return FakeProcess(command)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    result = asyncio.run(thumbnails._extract(source, target, 1, "ffmpeg"))
    assert result == target
    assert observations == [False]
    assert target.read_bytes().startswith(b"\xff\xd8")
    assert not list(target.parent.glob("*.tmp.jpg"))


def test_thumbnail_seek_points_ignore_non_finite_duration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Corrupt library metadata must not pass infinite seek times through to ffmpeg."""
    target = tmp_path / "cache" / "still.jpg"
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    captured: list[tuple[str, ...]] = []

    class FakeProcess:
        returncode = 0

        def __init__(self, command: tuple[str, ...]):
            self.command = command

        async def communicate(self):
            return b"\x80", b""

        async def wait(self):
            temporary = Path(self.command[-1])
            temporary.write_bytes(b"\xff\xd8" + b"complete-frame" * 100)
            return 0

    async def create_process(*command: str, **_kwargs):
        captured.append(command)
        return FakeProcess(command)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    asyncio.run(thumbnails._extract(source, target, float("inf"), "ffmpeg"))

    seek_times = [
        float(command[index + 1])
        for command in captured
        for index, token in enumerate(command)
        if token == "-ss"
    ]
    assert seek_times, "expected controlled thumbnail probe commands"
    assert all(math.isfinite(value) and value >= 0 for value in seek_times)


def test_thumbnail_requests_share_one_inflight_extraction(tmp_path: Path, monkeypatch) -> None:
    started = 0
    release = asyncio.Event()

    async def fake_extract(source: Path, target: Path, duration: float | None, ffmpeg: str) -> Path:
        nonlocal started
        started += 1
        await release.wait()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * 1100)
        return target

    monkeypatch.setattr(thumbnails, "_extract", fake_extract)

    async def run():
        first = asyncio.create_task(thumbnails.get_thumbnail(tmp_path, "b" * 64, "blobs/source.mp4", 2, "ffmpeg"))
        await asyncio.sleep(0)
        second = asyncio.create_task(thumbnails.get_thumbnail(tmp_path, "b" * 64, "blobs/source.mp4", 2, "ffmpeg"))
        await asyncio.sleep(0)
        assert started == 1
        release.set()
        a, b = await asyncio.gather(first, second)
        assert a == b
        assert started == 1
        assert not thumbnails._flights

    asyncio.run(run())


def test_cancelled_thumbnail_wait_does_not_cancel_shared_extraction(tmp_path: Path, monkeypatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_extract(source: Path, target: Path, duration: float | None, ffmpeg: str) -> Path:
        started.set()
        await release.wait()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * 1100)
        return target

    monkeypatch.setattr(thumbnails, "_extract", fake_extract)
    blob = "d" * 64

    async def run() -> None:
        abandoned = asyncio.create_task(
            thumbnails.get_thumbnail(tmp_path, blob, "blobs/source.mp4", 2, "ffmpeg"),
        )
        await started.wait()
        remaining = asyncio.create_task(
            thumbnails.get_thumbnail(tmp_path, blob, "blobs/source.mp4", 2, "ffmpeg"),
        )
        await asyncio.sleep(0)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        assert not remaining.done()
        release.set()
        result = await remaining
        assert result.is_file()
        assert not thumbnails._flights

    asyncio.run(run())


def test_cancelled_thumbnail_wait_clears_failed_inflight_task(tmp_path: Path, monkeypatch) -> None:
    """A cancelled client must not pin a finished flight entry that blocks retries."""
    attempts = 0

    async def flaky_extract(source: Path, target: Path, duration: float | None, ffmpeg: str) -> Path:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(0.15)
            raise RuntimeError("simulated ffmpeg failure")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * 1100)
        return target

    monkeypatch.setattr(thumbnails, "_extract", flaky_extract)
    blob = "c" * 64

    async def run() -> None:
        first = asyncio.create_task(
            thumbnails.get_thumbnail(tmp_path, blob, "blobs/source.mp4", 2, "ffmpeg"),
        )
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.sleep(0.2)
        assert not thumbnails._flights
        result = await thumbnails.get_thumbnail(tmp_path, blob, "blobs/source.mp4", 2, "ffmpeg")
        assert result.is_file()
        assert attempts == 2
        assert not thumbnails._flights

    asyncio.run(run())


def test_thumbnail_cache_identity_is_blob_and_transform_scoped() -> None:
    first = thumbnails.thumbnail_relative("1" * 64)
    second = thumbnails.thumbnail_relative("2" * 64)
    assert first.startswith("cache/thumbnails/v1/")
    assert first.endswith(".jpg")
    assert first != second


def test_prune_removes_cached_stills_without_a_library_video(tmp_path: Path) -> None:
    retained = tmp_path / thumbnails.thumbnail_relative("1" * 64)
    orphaned = tmp_path / thumbnails.thumbnail_relative("2" * 64)
    retained.parent.mkdir(parents=True)
    orphaned.parent.mkdir(parents=True)
    retained.write_bytes(b"retained")
    orphaned.write_bytes(b"orphaned")

    removed = thumbnails.prune_thumbnails(tmp_path, {"1" * 64})

    assert removed == 1
    assert retained.is_file()
    assert not orphaned.exists()


def test_prune_preserves_inflight_thumbnail_temp_files(tmp_path: Path) -> None:
    temporary = tmp_path / "cache" / "thumbnails" / "v1" / "ab" / ".abc123.uuid.tmp.jpg"
    orphaned = tmp_path / "cache" / "thumbnails" / "v1" / "ab" / "orphan.jpg"
    temporary.parent.mkdir(parents=True)
    temporary.write_bytes(b"partial")
    orphaned.write_bytes(b"orphan")

    removed = thumbnails.prune_thumbnails(tmp_path, set())

    assert removed == 1
    assert temporary.is_file()
    assert not orphaned.exists()


def test_cancelling_thumbnail_sample_kills_and_reaps_ffmpeg(monkeypatch) -> None:
    class FakeProcess:
        returncode = None
        killed = False
        waited = False

        async def communicate(self):
            await asyncio.Event().wait()

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.waited = True
            return self.returncode

    process = FakeProcess()

    async def create_process(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

    async def run():
        task = asyncio.create_task(thumbnails._sample_luma(Path("source.mp4"), 0, "ffmpeg"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert process.killed
    assert process.waited


def test_prune_does_not_follow_thumbnail_cache_symlink(tmp_path: Path) -> None:
    outside_cache = tmp_path / "other-cache"
    outside_cache.mkdir()
    image = outside_cache / "keep.jpg"
    image.write_bytes(b"do not remove")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "thumbnails").symlink_to(outside_cache, target_is_directory=True)

    assert thumbnails.prune_thumbnails(tmp_path, set()) == 0
    assert image.is_file()


def test_thumbnail_source_and_cache_paths_are_confined(tmp_path: Path, monkeypatch) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (tmp_path / "blobs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        asyncio.run(thumbnails.get_thumbnail(tmp_path, "c" * 64, "blobs/source.mp4", 2, "ffmpeg"))
