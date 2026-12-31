from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import uvicorn.logging

from engine.access_log import (
    RedactSignedMediaAccessLogFilter,
    install_uvicorn_access_log_redaction,
    redact_signed_url_query,
)
from engine.security import MediaSigner, SecretVault, confined, mask_secret, normalize_relative_posix_path, safe_filename, validate_youtube_url


def test_access_log_redacts_signed_media_query_params() -> None:
    line = '127.0.0.1:8001 - "GET /api/v1/files/jobs/x/clips/a.mp4?expires=1700000000&signature=AbCdEf HTTP/1.1" 200'
    redacted = redact_signed_url_query(line)
    assert "AbCdEf" not in redacted
    assert "1700000000" not in redacted
    assert "expires=[redacted]" in redacted
    assert "signature=[redacted]" in redacted


def test_access_log_redacts_percent_encoded_signed_query_param_names() -> None:
    url = "/api/v1/files/jobs/x/clips/a.mp4?%65xpires=1700000000&%73ignature=EncodedSecret&inline=1"
    redacted = redact_signed_url_query(url)
    assert "EncodedSecret" not in redacted
    assert "1700000000" not in redacted
    assert "%65xpires=[redacted]" in redacted
    assert "%73ignature=[redacted]" in redacted
    assert "inline=1" in redacted


def test_access_log_filter_preserves_uvicorn_formatter_args() -> None:
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:8001",
            "GET",
            "/api/v1/files/jobs/x/clips/a.mp4?expires=1700000000&signature=AbCdEf",
            "1.1",
            200,
        ),
        exc_info=None,
    )
    assert RedactSignedMediaAccessLogFilter().filter(record)
    formatter = uvicorn.logging.AccessFormatter(
        '%(levelname)s: %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    formatted = formatter.format(record)
    assert "AbCdEf" not in formatted
    assert "1700000000" not in formatted
    assert "expires=[redacted]" in formatted
    assert "signature=[redacted]" in formatted
    assert "200" in formatted


def test_access_log_filter_redacts_websocket_and_plain_message_records() -> None:
    log_filter = RedactSignedMediaAccessLogFilter()
    ws_record = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "WebSocket %s" 403',
        args=("127.0.0.1:8001", "/api/v1/files/jobs/x?expires=1700000000&signature=WsSecret"),
        exc_info=None,
    )
    assert log_filter.filter(ws_record)
    ws_formatted = ws_record.getMessage()
    assert "WsSecret" not in ws_formatted
    assert "1700000000" not in ws_formatted
    assert "signature=[redacted]" in ws_formatted

    plain_record = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="GET /api/v1/files/jobs/x?expires=1700000000&signature=PlainSecret",
        args=(),
        exc_info=None,
    )
    assert log_filter.filter(plain_record)
    plain_formatted = plain_record.getMessage()
    assert "PlainSecret" not in plain_formatted
    assert "signature=[redacted]" in plain_formatted


def test_access_log_redaction_stays_linear_on_repeated_question_marks() -> None:
    payload = "?" * 50_000 + "expires=1700000000&signature=LinearSecret"
    redacted = redact_signed_url_query(payload)
    assert "LinearSecret" not in redacted
    assert "1700000000" not in redacted
    assert "expires=[redacted]&signature=[redacted]" in redacted


def test_install_uvicorn_access_log_redaction_is_idempotent_and_wired_in_app() -> None:
    import engine.app  # noqa: F401  # Ensures module-level wiring runs

    # Verify engine.app wired the filter on import for both loggers before any manual install.
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        target = logging.getLogger(logger_name)
        matching = [flt for flt in target.filters if isinstance(flt, RedactSignedMediaAccessLogFilter)]
        assert len(matching) == 1

    access_captured: list[str] = []
    error_captured: list[str] = []

    class _CaptureHandler(logging.Handler):
        def __init__(self, sink: list[str]) -> None:
            super().__init__()
            self._sink = sink

        def emit(self, record: logging.LogRecord) -> None:
            self._sink.append(self.format(record))

    access_logger = logging.getLogger("uvicorn.access")
    error_logger = logging.getLogger("uvicorn.error")
    access_handler = _CaptureHandler(access_captured)
    access_handler.setFormatter(
        uvicorn.logging.AccessFormatter(
            '%(levelname)s: %(client_addr)s - "%(request_line)s" %(status_code)s',
            use_colors=False,
        )
    )
    error_handler = _CaptureHandler(error_captured)

    prev_access_level = access_logger.level
    prev_error_level = error_logger.level
    access_logger.setLevel(logging.INFO)
    error_logger.setLevel(logging.INFO)
    access_logger.addHandler(access_handler)
    error_logger.addHandler(error_handler)
    try:
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:8001",
            "GET",
            "/api/v1/library/assets/a1/preview?expires=1799999999&signature=WiredSecret&inline=1",
            "1.1",
            200,
        )
        error_logger.info(
            '%s - "WebSocket %s" 403',
            "127.0.0.1:8001",
            "/api/v1/files/ws?expires=1788888888&signature=WiredWsSecret",
        )
    finally:
        access_logger.removeHandler(access_handler)
        error_logger.removeHandler(error_handler)
        access_logger.setLevel(prev_access_level)
        error_logger.setLevel(prev_error_level)

    assert len(access_captured) == 1
    assert "WiredSecret" not in access_captured[0]
    assert "1799999999" not in access_captured[0]
    assert "expires=[redacted]&signature=[redacted]&inline=1" in access_captured[0]

    assert len(error_captured) == 1
    assert "WiredWsSecret" not in error_captured[0]
    assert "1788888888" not in error_captured[0]
    assert "expires=[redacted]&signature=[redacted]" in error_captured[0]

    # Verify repeated explicit installation is idempotent.
    install_uvicorn_access_log_redaction()
    install_uvicorn_access_log_redaction()
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        target = logging.getLogger(logger_name)
        matching = [flt for flt in target.filters if isinstance(flt, RedactSignedMediaAccessLogFilter)]
        assert len(matching) == 1


def test_nginx_conf_omits_query_string_from_access_log() -> None:
    import re

    nginx_conf = (Path(__file__).resolve().parents[2] / "docker" / "nginx.conf").read_text(encoding="utf-8")
    fmt_match = re.search(r"log_format\s+s6_no_query\s+(.*?);", nginx_conf, re.DOTALL)
    assert fmt_match is not None, "Expected s6_no_query log_format block"
    fmt_body = fmt_match.group(1)
    assert '"$request_method $uri $server_protocol"' in fmt_body
    for forbidden_var in ("$request\"", "$request_uri", "$args", "$query_string", "$http_referer"):
        assert forbidden_var not in fmt_body, f"Unexpected {forbidden_var} in s6_no_query log_format"

    access_logs = re.findall(r"^\s*access_log\s+([^;]+);", nginx_conf, re.MULTILINE)
    assert access_logs == ["/var/log/nginx/access.log s6_no_query", "off"]
    assert "proxy_pass $engine_upstream$request_uri;" in nginx_conf
    assert 'add_header Referrer-Policy "no-referrer" always;' in nginx_conf
    assert "add_header Content-Security-Policy " in nginx_conf


def test_nginx_conf_does_not_pass_on_client_supplied_forwarded_addresses() -> None:
    """The engine trusts private addresses, so a LAN client's own X-Forwarded-For
    would pick its creation-limit key and let it bypass the limit."""
    import re

    nginx_conf = (Path(__file__).resolve().parents[2] / "docker" / "nginx.conf").read_text(encoding="utf-8")
    assert re.findall(r"^\s*proxy_set_header\s+X-Forwarded-For\s+([^;]+);", nginx_conf, re.MULTILINE) == ["$remote_addr"]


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


def test_normalize_relative_posix_path_rejects_nul_and_control_chars() -> None:
    with pytest.raises(ValueError, match="Invalid relative path"):
        normalize_relative_posix_path("jobs/a/clips/x.mp4\x00/../other.mp4")
    with pytest.raises(ValueError, match="Invalid relative path"):
        normalize_relative_posix_path("jobs/a/\x1f/b.mp4")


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


def test_youtube_url_validation_requires_at_least_one_public_resolution(monkeypatch) -> None:
    url = "https://www.youtube.com/watch?v=8xEuFQz4E4A"
    monkeypatch.setattr("engine.security.socket.getaddrinfo", lambda *_args, **_kwargs: [])
    with pytest.raises(ValueError, match="could not be resolved"):
        validate_youtube_url(url)



@pytest.mark.parametrize("suffix", ["", "=", "==", " ", "\n", " \n", "=\n"])
def test_signed_link_accepts_equivalent_base64_padding_and_whitespace(tmp_path, monkeypatch, suffix: str) -> None:
    now = 2_000_000_000
    monkeypatch.setattr("engine.security.time.time", lambda: now)
    signer = MediaSigner(tmp_path / "signing.key", 30)
    expires, signature = signer.sign("jobs/one/clips/a.mp4")

    assert signer.verify("jobs/one/clips/a.mp4", expires, signature + suffix)
    assert not signer.verify("jobs/two/clips/a.mp4", expires, signature + suffix)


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
