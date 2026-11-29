from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.security import MediaSigner, SecretVault, confined, mask_secret, normalize_relative_posix_path, safe_filename, validate_youtube_url


def test_paths_and_filenames_are_confined(tmp_path) -> None:
    assert safe_filename("../../my clip?.mp4") == "my-clip-.mp4"
    with pytest.raises(ValueError):
        confined(tmp_path, "..", "outside.txt")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("jobs/foo//bar.mp4", "jobs/foo/bar.mp4"),
        ("jobs/foo/./bar.mp4", "jobs/foo/bar.mp4"),
        ("jobs/foo/../bar.mp4", "jobs/bar.mp4"),
    ],
)
def test_normalize_relative_posix_path_collapses_dot_segments(raw, expected) -> None:
    assert normalize_relative_posix_path(raw) == expected


def test_normalize_relative_posix_path_rejects_escape() -> None:
    with pytest.raises(ValueError, match="escapes"):
        normalize_relative_posix_path("../secrets/media-signing.key")


def test_url_import_rejects_unsupported_protocol_and_host() -> None:
    with pytest.raises(ValueError, match="public HTTPS YouTube"):
        validate_youtube_url("http://youtube.com/watch?v=one")
    with pytest.raises(ValueError, match="public HTTPS YouTube"):
        validate_youtube_url("https://127.0.0.1/video")


def test_supplied_youtube_urls_are_canonicalized(monkeypatch) -> None:
    monkeypatch.setattr("engine.security.socket.getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("142.250.70.206", 443))])
    fixture_path = Path(__file__).parents[2] / "tests" / "fixtures" / "youtube-live-sources.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))

    for source in fixture["sources"]:
        assert validate_youtube_url(source["url"]) == f"https://www.youtube.com/watch?v={source['videoId']}"


@pytest.mark.parametrize("url", [
    "https://youtu.be/8xEuFQz4E4A?t=10",
    "https://www.youtube.com/shorts/8xEuFQz4E4A?feature=share",
    "https://m.youtube.com/watch?v=8xEuFQz4E4A&list=untrusted",
])
def test_supported_youtube_shapes_share_one_canonical_url(url, monkeypatch) -> None:
    monkeypatch.setattr("engine.security.socket.getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("142.250.70.206", 443))])
    assert validate_youtube_url(url) == "https://www.youtube.com/watch?v=8xEuFQz4E4A"


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/redirect?q=https://example.com/video.mp4",
    "https://www.youtube.com/watch",
    "https://www.youtube.com/watch?v=too-short",
    "https://www.youtube.com/watch?v=8xEuFQz4E4A&v=KNVr5pHAygI",
    "https://youtu.be/8xEuFQz4E4A/extra",
])
def test_youtube_urls_reject_redirects_and_ambiguous_video_ids(url, monkeypatch) -> None:
    monkeypatch.setattr("engine.security.socket.getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("142.250.70.206", 443))])
    with pytest.raises(ValueError, match="YouTube video URL"):
        validate_youtube_url(url)



def test_signed_link_rejects_expiry_tampering_and_scope_changes(tmp_path, monkeypatch) -> None:
    now = 2_000_000_000
    monkeypatch.setattr("engine.security.time.time", lambda: now)
    signer = MediaSigner(tmp_path / "signing.key", 30)
    expires, signature = signer.sign("library-thumbnail:asset-a:blob-a:v1")

    assert signer.verify("library-thumbnail:asset-a:blob-a:v1", expires, signature)
    assert not signer.verify("library-thumbnail:asset-b:blob-a:v1", expires, signature)
    assert not signer.verify("library-thumbnail:asset-a:blob-b:v1", expires, signature)
    assert not signer.verify("library-thumbnail:asset-a:blob-a:v1", expires, signature[:-1] + ("A" if signature[-1] != "A" else "B"))
    assert not signer.verify("library-thumbnail:asset-a:blob-a:v1", now - 1, signature)
    assert not signer.verify("library-thumbnail:asset-a:blob-a:v1", now + 10_000, signature)


def test_confined_rejects_symlink_escape(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "thumbnails").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        confined(root, "thumbnails", "victim.jpg")


def test_secrets_encrypt_mask_and_signed_links_expire(tmp_path, monkeypatch) -> None:
    vault = SecretVault(tmp_path / "instance.key")
    secret = b'{"openrouterKey":"sk-or-v1-example-secret"}'
    encrypted = vault.encrypt(secret)
    assert secret not in encrypted
    assert vault.decrypt(encrypted) == secret
    assert mask_secret("sk-or-v1-example-secret") == "••••cret"

    signer = MediaSigner(tmp_path / "signing.key", 60)
    expires, signature = signer.sign("jobs/one/clips/a.mp4")
    assert signer.verify("jobs/one/clips/a.mp4", expires, signature)
    assert not signer.verify("jobs/two/clips/a.mp4", expires, signature)


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://untrusted.example", "Host": "127.0.0.1:8080"},
        {"Origin": "null", "Host": "127.0.0.1:8080"},
        {"Origin": "http://127.0.0.1.untrusted.example", "Host": "127.0.0.1:8080"},
        {"Sec-Fetch-Site": "cross-site", "Host": "127.0.0.1:8080"},
    ],
)
def test_state_changing_requests_reject_disallowed_cross_origin(headers: dict[str, str]) -> None:
    from fastapi.testclient import TestClient
    from engine.app import app

    client = TestClient(app)
    response = client.post("/api/v1/storage/cleanup", headers=headers)
    assert response.status_code == 403


def test_state_changing_multipart_request_rejects_disallowed_origin() -> None:
    from fastapi.testclient import TestClient
    from engine.app import app

    client = TestClient(app)
    response = client.post(
        "/api/v1/jobs/clip",
        data={"url": "https://www.youtube.com/watch?v=8xEuFQz4E4A"},
        headers={"Origin": "https://untrusted.example", "Host": "127.0.0.1:8080"},
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://127.0.0.1:8080", "Host": "127.0.0.1"},
        {"Origin": "http://127.0.0.1:8080", "Host": "127.0.0.1:8080"},
        {"Origin": "http://127.0.0.1:5173", "Host": "127.0.0.1:8001", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://localhost:5173", "Host": "127.0.0.1:8001", "Sec-Fetch-Site": "cross-site"},
        {"Host": "127.0.0.1:8080"},
    ],
)
def test_state_changing_requests_allow_same_origin_configured_and_direct_clients(headers: dict[str, str]) -> None:
    from fastapi.testclient import TestClient
    from engine.app import app

    client = TestClient(app)
    response = client.post("/api/v1/storage/cleanup", headers=headers)
    assert response.status_code == 200


def test_safe_get_requests_are_not_blocked_by_origin_guard() -> None:
    from fastapi.testclient import TestClient
    from engine.app import app

    client = TestClient(app)
    response = client.get("/api/health", headers={"Origin": "https://untrusted.example", "Host": "127.0.0.1:8080"})
    assert response.status_code == 200

