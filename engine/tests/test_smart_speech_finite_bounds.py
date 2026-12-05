from __future__ import annotations

from dataclasses import replace

import pytest

from engine.database import Database
from engine.jobs import JobManager, _validate_speech_timeline
from engine.library import LibraryRules
from engine.media import MediaError
from engine.models import Clip, Job, Project
from engine.providers import ProfileService
from engine.security import SecretVault


def _cluster(tmp_path):
    from engine.app import settings

    runtime = replace(settings, data_path=tmp_path)
    db = Database(tmp_path / "s6-cut.sqlite3")
    manager = JobManager(
        db, LibraryRules(db, tmp_path / "library"), ProfileService(db, SecretVault(tmp_path / "key")), runtime,
    )
    return db, manager


@pytest.mark.parametrize(
    ("start", "end"),
    [(float("nan"), 12.0), (0.0, float("inf")), (float("inf"), 12.0)],
)
def test_speech_timeline_validation_rejects_non_finite_saved_windows(start: float, end: float) -> None:
    clip = Clip(id="bad", index=1, state="queued", start=40.0, end=70.0, duration=30.0, opening_line="bad")
    object.__setattr__(clip, "start", start)
    object.__setattr__(clip, "end", end)

    with pytest.raises(MediaError, match="non-finite saved boundary"):
        _validate_speech_timeline([clip], 120.0)


def test_recovered_speech_job_verifies_finite_boundaries_before_render(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, manager = _cluster(tmp_path)
    clip = Clip(id="c", index=1, state="queued", start=0.0, end=12.0, duration=12.0, opening_line="Hello world")
    object.__setattr__(clip, "start", float("nan"))
    job = Job(
        id="j", project_id="p", mode="clip", style="educational", processing_mode="smart",
        state="recovered", stage="render", stage_label="Rendering", progress=40,
        clips=[clip], steps=manager._smart_steps(False),
    )
    private = {"min_duration": 8, "max_duration": 12}
    monkeypatch.setattr(manager, "_save", lambda *_args, **_kwargs: None)

    with pytest.raises(MediaError, match="non-finite saved boundary"):
        manager._verify_speech_boundaries(job, private, 120.0)

    boundary = next(step for step in job.steps if step.id == "boundaries")
    assert boundary.status == "failed"


def test_speech_timeline_accepts_in_bounds_windows() -> None:
    clips = [
        Clip(id="a", index=1, state="queued", start=0.0, end=10.0, duration=10.0, opening_line="A"),
        Clip(id="b", index=2, state="queued", start=12.0, end=24.0, duration=12.0, opening_line="B"),
    ]
    _validate_speech_timeline(clips, 30.0)