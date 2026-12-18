import hashlib
from pathlib import Path

from engine.database import Database, UNSORTED_FOLDER_ID
from engine.library import LibraryRules


def test_replacing_project_source_releases_old_blob_references(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"first source")

    first = rules.register_file(
        source, title="Source", media_type="video/mp4", origin="project-source",
        folder_id=UNSORTED_FOLDER_ID, project_id="project", job_id="job",
    )
    old_blob = first.blob_id
    source.write_bytes(b"updated source")
    second = rules.register_file(
        source, title="Source", media_type="video/mp4", origin="project-source",
        folder_id=UNSORTED_FOLDER_ID, project_id="project", job_id="job",
    )

    assert second.id == first.id
    assert second.blob_id != old_blob
    assert db.blob_reference_count(old_blob) == 0
    assert db.blob_reference_count(second.blob_id) == 3
