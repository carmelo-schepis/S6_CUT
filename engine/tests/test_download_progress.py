from __future__ import annotations

import json
import asyncio
import functools
import http.server
import math
import stat
import subprocess
import shutil
import sys
import threading
import time
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from engine.config import Settings
from engine.database import Database
from engine.jobs import JobManager
from engine.library import LibraryRules
from engine import media
from engine.media import DownloadStalled, TranscriptionCancelled, YOUTUBE_EXTRACTOR_ARGS, YOUTUBE_FORMAT_SELECTOR, _parse_download_line, _run_ytdlp_download, download_youtube, youtube_import_metadata
from engine.models import Job, Project
from engine.providers import ProfileService
from engine.security import SecretVault


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env()


def fake_downloader(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-ytdlp.py"
    script = f"#!{sys.executable}\nimport sys\nimport time\nfrom pathlib import Path\n{textwrap.indent(textwrap.dedent(body).strip(), '')}\n"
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
    assert command[command.index("--progress-template") + 1] == media.YTDLP_PROGRESS_TEMPLATE
    assert media.YTDLP_POSTPROCESS_TEMPLATE in command
    assert media.YTDLP_STREAM_SIZES in command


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


_DASH_MPD = '''<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT4S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period>
<AdaptationSet contentType="video" mimeType="video/mp4"><Representation id="v" codecs="avc1.64001e" width="640" height="360" bandwidth="2000000"><BaseURL>v.mp4</BaseURL></Representation></AdaptationSet>
<AdaptationSet contentType="audio" mimeType="audio/mp4"><Representation id="a" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="44100"><BaseURL>a.m4a</BaseURL></Representation></AdaptationSet>
</Period></MPD>'''


@pytest.fixture
def local_dash_server(tmp_path: Path, settings: Settings):
    if not shutil.which(settings.ffmpeg) or not shutil.which(settings.ffprobe) or not shutil.which(settings.ytdlp):
        pytest.skip("ffmpeg, ffprobe, and yt-dlp are required for the local DASH integration test")
    directory = tmp_path / "dash"
    directory.mkdir()
    subprocess.run([settings.ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=4", "-c:v", "libx264", "-b:v", "2M", "-movflags", "+faststart", str(directory / "v.mp4")], check=True)
    subprocess.run([settings.ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=d=4", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(directory / "a.m4a")], check=True)
    (directory / "m.mpd").write_text(_DASH_MPD, encoding="utf-8")

    gates: dict[str, threading.Event] = {}
    gate_released: dict[str, bool] = {}

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def copyfile(self, source, outputfile):
            route = self.path.split("?", 1)[0]
            gate = gates.get(route)
            if gate is not None:
                first = source.read(16384)
                outputfile.write(first)
                outputfile.flush()
                gate_released[route] = gate.wait(timeout=3.0)
            shutil.copyfileobj(source, outputfile)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", directory, gates, gate_released
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_ytdlp_local_dash_reports_monotonic_combined_progress(local_dash_server, tmp_path: Path, settings: Settings, monkeypatch) -> None:
    base, directory, gates, gate_released = local_dash_server
    release_video = threading.Event()
    gates["/v.mp4"] = release_video
    monkeypatch.setattr(media, "validate_youtube_url", lambda value: value)
    updates: list[dict[str, object]] = []
    video_size = (directory / "v.mp4").stat().st_size

    def progress_callback(update):
        updates.append(update)
        if update.get("phase") == "downloading" and update.get("status") == "downloading" and 0 < update.get("downloaded_bytes", 0) < video_size:
            release_video.set()

    output = media.download_youtube(f"{base}/m.mpd", tmp_path / "job", settings, progress_callback=progress_callback)
    live = [update for update in updates if update.get("phase") == "downloading"]
    assert live
    assert gate_released.get("/v.mp4") is True
    assert output.is_file()
    downloaded = [update["downloaded_bytes"] for update in live]
    percent = [update["percent"] for update in live if update.get("percent") is not None]
    assert downloaded == sorted(downloaded)
    assert percent == sorted(percent)
    assert downloaded[-1] == video_size + (directory / "a.m4a").stat().st_size


def test_real_ytdlp_audio_local_file_reports_live_bytes(local_dash_server, tmp_path: Path, settings: Settings, monkeypatch) -> None:
    base, directory, gates, gate_released = local_dash_server
    release_audio = threading.Event()
    gates["/a.m4a"] = release_audio
    monkeypatch.setattr(media, "validate_youtube_url", lambda value: value)
    updates: list[dict[str, object]] = []
    audio_size = (directory / "a.m4a").stat().st_size

    def progress_callback(update):
        updates.append(update)
        if update.get("phase") == "downloading" and update.get("status") == "downloading" and 0 < update.get("downloaded_bytes", 0) < audio_size:
            release_audio.set()

    media.download_youtube_audio(f"{base}/a.m4a", tmp_path / "job" / "background.mp3", settings, progress_callback=progress_callback)
    assert gate_released.get("/a.m4a") is True
    assert any(update.get("phase") == "downloading" and update.get("status") == "downloading" and update.get("downloaded_bytes", 0) > 0 for update in updates)


def test_known_stream_sizes_combine_progress(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('streams:[900, 100]', flush=True)
        print('download:downloading|450|900|NA|100|9|50.0%', flush=True)
        print('download:finished|900|900|NA|100|NA|100.0%', flush=True)
        print('download:downloading|50|100|NA|100|1|50.0%', flush=True)
        print('download:finished|100|100|NA|100|NA|100.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    _run_ytdlp_download([str(executable)], tmp_path, settings, progress_callback=updates.append)
    assert [(u["downloaded_bytes"], u["total_bytes"], u["percent"]) for u in updates if u.get("phase") == "downloading"] == [(450, 1000, 45), (900, 1000, 90), (950, 1000, 95), (1000, 1000, 100)]


def test_unknown_stream_sizes_do_not_drop_percent_or_exceed_total(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:downloading|100|100|NA|100|0|100.0%', flush=True)
        print('download:finished|100|100|NA|100|NA|100.0%', flush=True)
        print('download:downloading|10|100|NA|100|1|10.0%', flush=True)
        print('download:downloading|50|100|NA|100|1|50.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    _run_ytdlp_download([str(executable)], tmp_path, settings, progress_callback=updates.append)
    live = [u for u in updates if u.get("phase") == "downloading"]
    assert [u["percent"] for u in live] == [100.0, 100.0, 100.0, 100.0]
    assert [u["downloaded_bytes"] for u in live] == sorted(u["downloaded_bytes"] for u in live)
    assert all(u["total_bytes"] is None or u["downloaded_bytes"] <= u["total_bytes"] for u in live)
    assert live[2]["total_bytes"] is None
    assert live[3]["total_bytes"] is None


def test_finished_with_na_downloaded_bytes_counts_completed_stream(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:finished|NA|900|NA|NA|NA|100.0%', flush=True)
        print('download:downloading|50|100|NA|100|1|50.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    _run_ytdlp_download([str(executable)], tmp_path, settings, progress_callback=updates.append)
    live = [u for u in updates if u.get("phase") == "downloading"]
    assert live[0]["downloaded_bytes"] == 900
    assert live[1]["downloaded_bytes"] == 950


@pytest.mark.parametrize("line", ["streams:{", "streams:[]", "streams:[-1, 100]", "streams:[0, 100]", "streams:[null, 100]", "streams:[true, 100]", "download:finished|1|1|NA|NA|NA|100%"])
def test_parse_stream_sizes_rejects_invalid_lines(line: str) -> None:
    assert media._parse_stream_sizes(line) is None


def test_parse_stream_sizes_adds_all_positive_integer_sizes() -> None:
    assert media._parse_stream_sizes("streams:[900,100]") == 1000
    assert media._parse_stream_sizes('streams:[{"format_id":"v","filesize":900},{"format_id":"a","filesize":100}]') == 1000
    assert media._parse_stream_sizes('streams:[{"format_id":"v","filesize":900},{"format_id":"a"}]') is None
    assert media._parse_stream_sizes(f"streams:[{10**400}]") is None


def test_pause_survives_live_download_progress(tmp_path: Path, settings: Settings) -> None:
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    job = Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny")
    database.save_job(job, {})
    job = database.get_job("j")
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 1, "total_bytes": 100})
    asyncio.run(manager.control("j", "pause"))
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 20, "total_bytes": 100})
    assert database.get_job("j").state == "paused"


def test_pause_survives_download_complete_callback(tmp_path: Path, settings: Settings) -> None:
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny"), {})
    stale_job = database.get_job("j")
    asyncio.run(manager.control("j", "pause"))
    manager._download_progress(stale_job, {}, {"phase": "complete", "downloaded_bytes": 100, "total_bytes": 100, "percent": 100})
    saved = database.get_job("j")
    assert saved.state == "paused"
    assert saved.download_progress.phase == "complete"


def test_download_progress_unknown_total_on_retry_clears_previous_total(tmp_path: Path, settings: Settings) -> None:
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny"), {})
    job = database.get_job("j")
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 80, "total_bytes": 100})
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 150, "total_bytes": None})
    saved = database.get_job("j").download_progress
    assert saved.downloaded_bytes == 150
    assert saved.total_bytes is None


def test_pause_longer_than_stall_timeout_does_not_stall(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:downloading|100|100|NA|100|0|100.0%', flush=True)
        time.sleep(1.5)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    calls = 0

    def cancellation_callback() -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            time.sleep(1.0)
        return False

    result = _run_ytdlp_download(
        [str(executable)], tmp_path, replace(settings, ytdlp_inactivity_timeout=.9),
        cancellation_callback=cancellation_callback,
    )
    assert calls >= 2
    assert result == [tmp_path / "source-fixture.mp4"]


def test_multiple_lines_in_single_write_are_all_drained_before_timeout(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        sys.stdout.write('streams:[900,100]\\ndownload:downloading|450|900|NA|100|9|50.0%\\n')
        sys.stdout.flush()
        time.sleep(0.6)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    result = _run_ytdlp_download([str(executable)], tmp_path, replace(settings, ytdlp_setup_timeout=0.3, ytdlp_inactivity_timeout=2.0), progress_callback=updates.append)
    assert result == [tmp_path / "source-fixture.mp4"]
    assert any(update.get("downloaded_bytes") == 450 for update in updates)


def test_postprocessing_does_not_trigger_byte_inactivity_stall(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:finished|100|100|NA|100|NA|100.0%', flush=True)
        print('postprocess:started', flush=True)
        time.sleep(0.6)
        print('postprocess:finished', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    result = _run_ytdlp_download([str(executable)], tmp_path, replace(settings, ytdlp_inactivity_timeout=0.3, ytdlp_setup_timeout=3.0))
    assert result == [tmp_path / "source-fixture.mp4"]


def test_resume_after_paused_save_is_not_overwritten_by_later_worker_save(tmp_path: Path, settings: Settings) -> None:
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny"), {})
    worker_job = database.get_job("j")
    assert worker_job is not None
    asyncio.run(manager.control("j", "pause"))
    manager._download_progress(worker_job, {}, {"phase": "complete", "downloaded_bytes": 100, "total_bytes": 100, "percent": 100})
    assert database.get_job("j").state == "paused"
    assert worker_job.state == "active"
    asyncio.run(manager.control("j", "resume"))
    assert database.get_job("j").state == "queued"
    manager._save(worker_job, {})
    assert database.get_job("j").state == "active"


def test_resume_keeps_job_paused_when_queue_is_full(tmp_path: Path, settings: Settings) -> None:
    database, manager = _job_manager(tmp_path, replace(settings, max_queued_jobs=1))
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny"), {})
    asyncio.run(manager.control("j", "pause"))
    asyncio.run(manager.enqueue("other"))
    with pytest.raises(Exception, match="queue is full"):
        asyncio.run(manager.control("j", "resume"))
    assert database.get_job("j").state == "paused"
    # When a worker already holds this job (paused in _cooperate), resume succeeds without a new slot.
    with manager.job_locks["j"]:
        asyncio.run(manager.control("j", "resume"))
    assert database.get_job("j").state == "queued"
    asyncio.run(manager.control("j", "pause"))
    manager.queue.get_nowait()
    asyncio.run(manager.control("j", "resume"))
    assert database.get_job("j").state == "queued"


def test_split_download_progress_stays_monotonic_on_fragment_restart_and_size_growth(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('streams:[{"format_id":"v","filesize":900},{"format_id":"a","filesize":100}]', flush=True)
        print('download:downloading|700|900|NA|100|3|77.8%', flush=True)
        print('download:downloading|100|900|NA|100|9|11.1%', flush=True)
        print('download:finished|900|900|NA|100|NA|100.0%', flush=True)
        print('download:downloading|50|500|NA|100|4|10.0%', flush=True)
        print('download:downloading|75|100|NA|100|1|75.0%', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    _run_ytdlp_download([str(executable)], tmp_path, settings, progress_callback=updates.append)
    live = [u for u in updates if u.get("phase") == "downloading"]
    downloaded = [u["downloaded_bytes"] for u in live]
    totals = [u["total_bytes"] for u in live if u.get("total_bytes") is not None]
    percent = [u["percent"] for u in live]
    assert downloaded == sorted(downloaded)
    assert totals == sorted(totals)
    assert percent == sorted(percent)
    assert live[-1]["downloaded_bytes"] == 975
    assert live[-1]["total_bytes"] == 1400
    assert live[-1]["percent"] == 90.0
    assert live[-1]["eta_seconds"] == pytest.approx(4.25)


def test_unknown_second_stream_keeps_total_none_and_corrupt_total_preserves_saved_total(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        print('download:finished|100|100|NA|100|NA|100.0%', flush=True)
        print('download:downloading|25|NA|NA|50|NA|NA', flush=True)
        Path('source-fixture.mp4').write_bytes(b'video')
    """)
    updates: list[dict[str, object]] = []
    _run_ytdlp_download([str(executable)], tmp_path, settings, progress_callback=updates.append)
    live = [u for u in updates if u.get("phase") == "downloading"]
    assert live[1]["downloaded_bytes"] == 125
    assert live[1]["total_bytes"] is None
    assert live[1]["percent"] == 100.0

    corrupt_parsed = _parse_download_line("download:downloading|90|inf|NA|50|NA|NA")
    assert corrupt_parsed is not None
    assert "total_bytes" not in corrupt_parsed
    garbage_parsed = _parse_download_line("download:downloading|95|garbage|NA|50|NA|NA")
    assert garbage_parsed is not None
    assert "total_bytes" not in garbage_parsed
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="active", source_name="s.mp4", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="active", stage="source", stage_label="Downloading", progress=5, style="funny"), {})
    job = database.get_job("j")
    manager._download_progress(job, {}, {"phase": "downloading", "downloaded_bytes": 80, "total_bytes": 100})
    manager._download_progress(job, {}, {"phase": "downloading", **corrupt_parsed})
    assert database.get_job("j").download_progress.total_bytes == 100
    over_parsed = _parse_download_line("download:downloading|150|inf|NA|50|NA|NA")
    assert over_parsed is not None
    manager._download_progress(job, {}, {"phase": "downloading", **over_parsed})
    saved = database.get_job("j").download_progress
    assert saved.downloaded_bytes == 150
    assert saved.total_bytes == 150


def test_trailing_error_line_written_right_before_exit_is_drained(tmp_path: Path, settings: Settings) -> None:
    executable = fake_downloader(tmp_path, """
        time.sleep(0.35)
        sys.stdout.write('ERROR: HTTP Error 403: Forbidden\\n')
        sys.stdout.flush()
        raise SystemExit(1)
    """)
    with pytest.raises(media.MediaError, match="HTTP Error 403"):
        _run_ytdlp_download([str(executable)], tmp_path, replace(settings, ytdlp_setup_timeout=5.0))


BOT_CHECK = "ERROR: [youtube] fTVN19h4nMg: Sign in to confirm you’re not a bot. This helps protect our community. Use --cookies-from-browser or --cookies for the authentication."


def youtube_that_blocks(tmp_path: Path, settings: Settings, monkeypatch, times: int) -> tuple[Settings, Path]:
    """A yt-dlp that answers with the bot check `times` times, then downloads. Every start adds a line to the returned file."""
    starts = tmp_path / "starts.txt"
    executable = fake_downloader(tmp_path, f"""
        starts = Path({str(starts)!r})
        with starts.open("a") as log:
            log.write("start\\n")
        if len(starts.read_text().splitlines()) <= {times}:
            print({BOT_CHECK!r})
            raise SystemExit(1)
        Path("source-video.mp4").write_bytes(b"video")
        Path("song.mp3").write_bytes(b"song")
    """)
    monkeypatch.setattr("engine.media.validate_youtube_url", lambda value: value)
    monkeypatch.setattr("engine.media.probe", lambda *args, **kwargs: {"duration": 1})
    monkeypatch.setattr("engine.media.validate_audio_track", lambda *args, **kwargs: None)
    monkeypatch.setattr("engine.media.YOUTUBE_BOT_CHECK_WAITS", (0.01, 0.01, 0.01))
    return replace(settings, ytdlp=str(executable)), starts


@pytest.mark.parametrize("blocks", [1, 3])
def test_video_download_tries_again_when_youtube_asks_for_its_bot_check(tmp_path: Path, settings, monkeypatch, blocks) -> None:
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, blocks)
    updates: list[dict] = []
    source = download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings, progress_callback=updates.append)
    assert source.read_bytes() == b"video"
    assert len(starts.read_text().splitlines()) == blocks + 1
    waits = [update["message"] for update in updates if update["phase"] == "retrying"]
    assert len(waits) == blocks
    assert all(f"(try {number} of 4)" in message for number, message in enumerate(waits, start=2))


@pytest.mark.parametrize("kind", ["video", "song"])
def test_lasting_bot_check_stops_after_the_last_try_with_a_short_reason(tmp_path: Path, settings, monkeypatch, kind) -> None:
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 99)
    with pytest.raises(media.YouTubeBotCheck) as failure:
        if kind == "video":
            download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings)
        else:
            media.download_youtube_audio("https://www.youtube.com/watch?v=fixture", tmp_path / "music" / "song.mp3", settings)
    assert len(starts.read_text().splitlines()) == 4
    message = str(failure.value)
    assert "try again" in message and "cookies" not in message and "http" not in message
    assert len(message) <= 120, "the Downloader cuts an error at 120 characters"


def test_song_download_tries_again_when_youtube_asks_for_its_bot_check(tmp_path: Path, settings, monkeypatch) -> None:
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 1)
    target = tmp_path / "music" / "song.mp3"
    assert media.download_youtube_audio("https://www.youtube.com/watch?v=fixture", target, settings) == target
    assert len(starts.read_text().splitlines()) == 2


def test_stop_during_the_bot_check_wait_ends_the_import(tmp_path: Path, settings, monkeypatch) -> None:
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 99)
    monkeypatch.setattr("engine.media.YOUTUBE_BOT_CHECK_WAITS", (60,))
    updates: list[dict] = []
    began = time.monotonic()
    with pytest.raises(TranscriptionCancelled):
        download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings,
                         progress_callback=updates.append, cancellation_callback=lambda: any(update["phase"] == "retrying" for update in updates))
    assert time.monotonic() - began < 10
    assert len(starts.read_text().splitlines()) == 1


@pytest.mark.parametrize("asked_first", [True, False])
def test_unavailable_answer_counts_as_a_block_only_after_a_bot_check(tmp_path: Path, settings, monkeypatch, asked_first) -> None:
    # YouTube answers this for videos that do exist while it is refusing an address.
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 2)
    executable = Path(settings.ytdlp)
    unavailable = repr("ERROR: [youtube] fTVN19h4nMg: Video unavailable. This video is not available")
    condition = "len(starts.read_text().splitlines()) == 2" if asked_first else "True"
    script = executable.read_text(encoding="utf-8")
    executable.write_text(script.replace(f"print({BOT_CHECK!r})", f"print({unavailable} if {condition} else {BOT_CHECK!r})"), encoding="utf-8")
    if asked_first:
        assert download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings).is_file()
        assert len(starts.read_text().splitlines()) == 3
    else:
        with pytest.raises(media.MediaError, match="not available"):
            download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings)
        assert len(starts.read_text().splitlines()) == 1


def test_other_youtube_sign_in_errors_are_not_retried(tmp_path: Path, settings, monkeypatch) -> None:
    settings, starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 99)
    executable = Path(settings.ytdlp)
    executable.write_text(executable.read_text(encoding="utf-8").replace("confirm you’re not a bot", "confirm your age"), encoding="utf-8")
    with pytest.raises(media.MediaError, match="confirm your age"):
        download_youtube("https://www.youtube.com/watch?v=fixture", tmp_path / "job", settings)
    assert len(starts.read_text().splitlines()) == 1


def test_blocked_import_saves_the_short_reason_on_the_job(tmp_path: Path, settings, monkeypatch) -> None:
    settings, _starts = youtube_that_blocks(tmp_path, settings, monkeypatch, 99)
    database, manager = _job_manager(tmp_path, settings)
    database.save_project(Project(id="p", name="p", mode="clip", style="funny", state="queued", source_name="YouTube import", source_kind="youtube", requested_count=1))
    database.save_job(Job(id="j", project_id="p", mode="clip", state="queued", stage="queued", stage_label="Queued", progress=0, style="funny"), {"url": "https://www.youtube.com/watch?v=fixture"})
    manager._process("j")
    job = database.get_job("j")
    assert job.state == "failed"
    assert job.error == media.YOUTUBE_BOT_CHECK_MESSAGE
    assert job.download_progress.message == media.YOUTUBE_BOT_CHECK_MESSAGE
    assert [project.id for project in database.list_projects()] == ["p"]
