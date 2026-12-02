from __future__ import annotations

import json
import math
import stat
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from engine.config import Settings
from engine.database import Database
from engine.jobs import JobManager
from engine.library import LibraryRules
from engine.media import DownloadStalled, TranscriptionCancelled, YOUTUBE_EXTRACTOR_ARGS, YOUTUBE_FORMAT_SELECTOR, _parse_download_line, _run_ytdlp_download, download_youtube, youtube_import_metadata
from engine.models import Job, Project
from engine.providers import ProfileService
from engine.security import SecretVault


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env()


def fake_downloader(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-ytdlp.py"
    script = f"#!{sys.executable}\nimport time\nfrom pathlib import Path\n{textwrap.indent(textwrap.dedent(body).strip(), '')}\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_youtube_import_metadata_prefers_channel_and_consumes_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "source-video.mp4"
    source.write_bytes(b"video")
    info = source.with_suffix(".info.json")
    info.write_text(json.dumps({"title": "  A\nVideo  ", "channel": " Maker {One} ", "uploader": "Fallback"}), encoding="utf-8")

    assert youtube_import_metadata(source) == {"title": "A Video", "creator": "Maker {One}"}
    assert not info.exists()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"uploader": "Uploader 🎬"}, "Uploader 🎬"),
        ({"creator": "Creator; {One}"}, "Creator; {One}"),
        ({"channel": "   \u0001   "}, None),
    ],
)
def test_youtube_import_metadata_creator_fallbacks_and_sanitization(tmp_path: Path, payload: dict[str, str], expected: str | None) -> None:
    source = tmp_path / "source-video.mp4"
    source.write_bytes(b"video")
    source.with_suffix(".info.json").write_text(json.dumps(payload), encoding="utf-8")

    metadata = youtube_import_metadata(source)
    assert (metadata or {}).get("creator") == expected


def test_youtube_format_selection_prefers_separate_video_audio_with_1080p_ceiling() -> None:
    assert YOUTUBE_FORMAT_SELECTOR == "bv*[height<=1080]+ba/b[height<=1080]"
    assert "+ba" in YOUTUBE_FORMAT_SELECTOR
    assert "height<=1080" in YOUTUBE_FORMAT_SELECTOR


def test_download_youtube_passes_quality_selector_and_keeps_progress_contract(tmp_path: Path, settings, monkeypatch) -> None:
    source = tmp_path / "source-video.mp4"
    source.write_bytes(b"video")
    commands: list[list[str]] = []
    canonical_url = "https://www.youtube.com/watch?v=8xEuFQz4E4A"
    monkeypatch.setattr("engine.media.validate_youtube_url", lambda _value: canonical_url)
    monkeypatch.setattr("engine.media.probe", lambda *args, **kwargs: {"duration": 1})

    def run(command, target_dir, *args, **kwargs):
        commands.append(command)
        return [source]

    monkeypatch.setattr("engine.media._run_ytdlp_download", run)
    assert download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path, settings) == source.resolve()
    command = commands[0]
    assert command[-1] == canonical_url
    assert command[command.index("--format") + 1] == YOUTUBE_FORMAT_SELECTOR
    assert command[command.index("--merge-output-format") + 1] == "mp4"
    extractor_args = [command[index + 1] for index, value in enumerate(command) if value == "--extractor-args"]
    assert extractor_args == list(YOUTUBE_EXTRACTOR_ARGS)


def test_download_youtube_uses_explicit_clients_only_as_compatibility_fallback(tmp_path: Path, settings, monkeypatch) -> None:
    source = tmp_path / "source-video.mp4"
    source.write_bytes(b"video")
    commands: list[list[str]] = []
    monkeypatch.setattr("engine.media.validate_youtube_url", lambda value: value)
    monkeypatch.setattr("engine.media.probe", lambda *args, **kwargs: {"duration": 1})

    def run(command, target_dir, *args, **kwargs):
        commands.append(command)
        return [] if len(commands) == 1 else [source]

    monkeypatch.setattr("engine.media._run_ytdlp_download", run)
    assert download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path, settings) == source.resolve()
    primary_args = [commands[0][index + 1] for index, value in enumerate(commands[0]) if value == "--extractor-args"]
    assert primary_args == list(YOUTUBE_EXTRACTOR_ARGS)
    fallback = commands[1]
    fallback_args = [fallback[index + 1] for index, value in enumerate(fallback) if value == "--extractor-args"]
    assert fallback_args == [*YOUTUBE_EXTRACTOR_ARGS, "youtube:player_client=android,web,web_music"]
    assert fallback[-1] == "https://www.youtube.com/watch?v=fixture"


def test_progress_parser_preserves_unknown_length() -> None:
    parsed = _parse_download_line("download:downloading|1048576|NA|NA|512000|NA|NA")
    assert parsed == {
        "status": "downloading", "downloaded_bytes": 1048576, "total_bytes": None,
        "speed_bytes_per_second": 512000, "eta_seconds": None, "percent": None,
    }


@pytest.mark.parametrize(
    "downloaded",
    ["inf", "-inf", "nan", "1e309", "-1", "1e100"],
)
def test_progress_parser_ignores_non_finite_or_negative_byte_fields(downloaded) -> None:
    assert _parse_download_line(f"download:downloading|{downloaded}|1000|NA|100|9|10.0%") is None


def test_ytdlp_corrupt_progress_line_does_not_abort_import(tmp_path: Path, settings) -> None:
    """A single malformed progress template must not kill an otherwise healthy import."""
    executable = fake_downloader(
        tmp_path,
        """
        print('download:downloading|inf|1000|NA|100|9|10.0%', flush=True)
        print('download:downloading|500|1000|NA|200|5|50.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
        """,
    )
    result = _run_ytdlp_download(
        [str(executable)], tmp_path,
        replace(settings, ytdlp_connect_timeout=1, ytdlp_inactivity_timeout=5),
    )
    assert result == [tmp_path / "source-fixture.mp4"]


def test_download_reports_real_bytes_and_completion(tmp_path: Path, settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:downloading|100|1000|NA|100|9|10.0%', flush=True)
        time.sleep(.1)
        print('download:downloading|1000|1000|NA|200|0|100.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    result = _run_ytdlp_download(
        [str(executable)], tmp_path, replace(settings, ytdlp_connect_timeout=1, ytdlp_inactivity_timeout=2),
        progress_callback=updates.append,
    )
    assert result == [tmp_path / "source-fixture.mp4"]
    assert [item["downloaded_bytes"] for item in updates if "downloaded_bytes" in item] == [0, 100, 1000]
    assert updates[-1]["phase"] == "downloading"


def test_download_stall_is_detected_without_waiting_for_process_exit(tmp_path: Path, settings) -> None:
    executable = fake_downloader(tmp_path, "print('download:downloading|100|1000|NA|100|9|10.0%', flush=True)\ntime.sleep(1.2)")
    updates: list[dict[str, object]] = []
    with pytest.raises(DownloadStalled, match="stalled"):
        _run_ytdlp_download(
            [str(executable)], tmp_path, replace(settings, ytdlp_connect_timeout=1, ytdlp_inactivity_timeout=.3),
            progress_callback=updates.append,
        )
    assert updates[-1]["phase"] == "stalled"


def test_setup_phase_uses_its_own_budget_not_the_socket_timeout(tmp_path: Path, settings) -> None:
    """A silent setup phase (player fetch, JS challenge, PO token) must not be
    killed by the per-socket connect timeout before the first byte arrives."""
    executable = fake_downloader(tmp_path, """
        time.sleep(.6)
        print('download:downloading|1000|1000|NA|200|0|100.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    result = _run_ytdlp_download(
        [str(executable)], tmp_path,
        replace(settings, ytdlp_connect_timeout=1, ytdlp_setup_timeout=5, ytdlp_inactivity_timeout=5),
    )
    assert result == [tmp_path / "source-fixture.mp4"]


def test_setup_timeout_reports_the_setup_reason_not_a_byte_stall(tmp_path: Path, settings) -> None:
    executable = fake_downloader(tmp_path, "time.sleep(3)")
    updates: list[dict[str, object]] = []
    with pytest.raises(DownloadStalled, match="Preparing"):
        _run_ytdlp_download(
            [str(executable)], tmp_path,
            replace(settings, ytdlp_connect_timeout=10, ytdlp_setup_timeout=.3, ytdlp_inactivity_timeout=10),
            progress_callback=updates.append,
        )
    assert updates[-1]["phase"] == "stalled"
    assert "Preparing" in str(updates[-1]["message"])


def test_download_cancellation_terminates_worker_and_keeps_partial_directory(tmp_path: Path, settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:downloading|100|1000|NA|100|9|10.0%', flush=True)
        time.sleep(2)
    """)
    with pytest.raises(TranscriptionCancelled):
        _run_ytdlp_download(
            [str(executable)], tmp_path, replace(settings, ytdlp_connect_timeout=1, ytdlp_inactivity_timeout=5),
            cancellation_callback=lambda: True,
        )
    assert tmp_path.is_dir()


def test_repeated_unchanged_byte_counts_do_not_hide_a_stalled_download(tmp_path: Path, settings) -> None:
    executable = fake_downloader(tmp_path, """
        for _ in range(20):
            print('download:downloading|100|1000|NA|0|9|10.0%', flush=True)
            time.sleep(.1)
    """)
    with pytest.raises(DownloadStalled):
        _run_ytdlp_download([str(executable)], tmp_path, replace(settings, ytdlp_inactivity_timeout=.3))


def _job_manager(tmp_path: Path, settings: Settings) -> tuple[Database, JobManager]:
    test_settings = replace(settings, data_path=tmp_path)
    database = Database(tmp_path / "s6-cut.sqlite3")
    manager = JobManager(
        database,
        LibraryRules(database, tmp_path / "library"),
        ProfileService(database, SecretVault(tmp_path / "secrets" / "instance.key")),
        test_settings,
    )
    return database, manager


@pytest.mark.parametrize(
    ("corrupt", "expected_bytes", "expected_total", "expected_percent"),
    [
        ({"downloaded_bytes": float("inf")}, 512, 1024, 50.0),
        ({"downloaded_bytes": float("nan")}, 512, 1024, 50.0),
        ({"total_bytes": float("inf"), "downloaded_bytes": 100}, 100, 1024, pytest.approx(9.765625)),
        ({"percent": float("nan"), "downloaded_bytes": 250, "total_bytes": 1000}, 250, 1000, None),
        ({"percent": 150, "downloaded_bytes": 500, "total_bytes": 1000}, 500, 1000, 100.0),
        ({"speed_bytes_per_second": float("inf"), "eta_seconds": -5, "downloaded_bytes": 300, "total_bytes": 900}, 300, 900, pytest.approx(33.3333333)),
    ],
)
def test_download_progress_survives_non_finite_worker_payloads(
    tmp_path: Path, settings: Settings, corrupt: dict, expected_bytes: int, expected_total: int, expected_percent,
) -> None:
    """The job worker must not crash when a progress callback carries corrupt numbers."""
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    job = Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny")
    database.save_job(job, {})
    job = database.get_job("j")
    prior = {"phase": "downloading", "downloaded_bytes": 512, "total_bytes": 1024, "percent": 50.0, "speed_bytes_per_second": 1.0, "eta_seconds": 10.0}
    manager._download_progress(job, {}, prior)
    job = database.get_job("j")
    manager._download_progress(job, {}, {"phase": "downloading", **corrupt})
    saved = database.get_job("j")
    assert saved.download_progress is not None
    assert saved.download_progress.downloaded_bytes == expected_bytes
    assert saved.download_progress.total_bytes == expected_total
    if expected_percent is None:
        assert saved.download_progress.percent is None
    else:
        assert saved.download_progress.percent == expected_percent
    assert saved.download_progress.speed_bytes_per_second is None or math.isfinite(saved.download_progress.speed_bytes_per_second)
    assert saved.download_progress.eta_seconds is None or math.isfinite(saved.download_progress.eta_seconds)
    assert math.isfinite(saved.progress)


@pytest.mark.parametrize(("phase", "expected_bytes"), [("connecting", 512), ("downloading", 0)])
def test_download_progress_zero_bytes_preserves_resume_checkpoint_only_while_connecting(
    tmp_path: Path, settings: Settings, phase: str, expected_bytes: int,
) -> None:
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    job = Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny")
    database.save_job(job, {})
    job = database.get_job("j")
    assert job is not None
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 512, "total_bytes": 1024})
    job = database.get_job("j")
    assert job is not None
    manager._download_progress(job, {}, {"phase": phase, "downloaded_bytes": 0})
    saved = database.get_job("j")
    assert saved is not None
    assert saved.download_progress is not None
    assert saved.download_progress.downloaded_bytes == expected_bytes


def test_fragment_restart_byte_regression_does_not_trigger_byte_stall(tmp_path: Path, settings: Settings) -> None:
    """yt-dlp can report a lower downloaded_bytes after a fragment restart."""
    executable = fake_downloader(
        tmp_path,
        """
        print('download:downloading|900000|1000000|NA|500000|5|90.0%', flush=True)
        progressed = 100000
        for _ in range(40):
            print(f'download:downloading|{progressed}|1000000|NA|200000|60|10.0%', flush=True)
            progressed += 25000
            time.sleep(.05)
        Path('source-fixture.mp4').write_bytes(b'video')
        """,
    )
    updates: list[dict[str, object]] = []
    result = _run_ytdlp_download(
        [str(executable)],
        tmp_path,
        replace(settings, ytdlp_connect_timeout=1, ytdlp_setup_timeout=5, ytdlp_inactivity_timeout=1),
        progress_callback=updates.append,
    )
    assert result == [tmp_path / "source-fixture.mp4"]
    assert not any(item.get("phase") == "stalled" for item in updates)
