"""Tests for packman downloader and release metadata caching."""

import json
import urllib.error
from unittest import mock
from packman.downloader import (
    _load_cached_release,
    _save_cached_release,
    _fetch_github_release,
)


def test_load_save_cached_release(tmp_path):
    """Test saving and loading release cache."""
    cache_file = tmp_path / "test.json"
    data = {"tag_name": "v1.0.0", "assets": []}

    # Not found
    loaded, etag = _load_cached_release(cache_file, is_latest=False, force=False)
    assert loaded is None
    assert etag is None

    # Save and reload
    _save_cached_release(cache_file, data, etag='"12345"')
    loaded, etag = _load_cached_release(cache_file, is_latest=False, force=False)
    assert loaded == data
    assert etag == '"12345"'

    # Force bypasses cache
    loaded, etag = _load_cached_release(cache_file, is_latest=False, force=True)
    assert loaded is None
    assert etag is None


def test_fetch_github_release_uses_cache(tmp_path):
    """Test that _fetch_github_release reads from cache without making HTTP requests."""
    cache_dir = tmp_path / "releases"
    cache_file = cache_dir / "github" / "owner" / "repo" / "v1.0.0.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cached_payload = {
        "tag_name": "v1.0.0",
        "assets": [{"name": "bin", "browser_download_url": "http://example.com/bin"}],
    }
    cache_file.write_text(
        json.dumps({"data": cached_payload, "etag": "abc"}), encoding="utf-8"
    )

    with mock.patch("packman.downloader._RELEASES_CACHE_DIR", cache_dir):
        with mock.patch("packman.downloader._http_get") as mock_http:
            res = _fetch_github_release("owner", "repo", "v1.0.0")
            assert res == cached_payload
            mock_http.assert_not_called()


def test_fetch_github_release_rate_limit_fallback(tmp_path, capsys):
    """Test that _fetch_github_release falls back to cached data on rate limit."""
    cache_dir = tmp_path / "releases"
    cache_file = cache_dir / "github" / "owner" / "repo" / "latest.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cached_payload = {"tag_name": "v1.2.0", "assets": []}
    cache_file.write_text(
        json.dumps({"data": cached_payload, "etag": "abc"}), encoding="utf-8"
    )

    rate_limit_exc = urllib.error.HTTPError(
        "https://api.github.com", 403, "rate limit exceeded", {}, None
    )

    with mock.patch("packman.downloader._RELEASES_CACHE_DIR", cache_dir):
        with mock.patch("packman.downloader._http_get", side_effect=rate_limit_exc):
            res = _fetch_github_release("owner", "repo", "latest", force=True)
            assert res == cached_payload
            out = capsys.readouterr().out
            assert "GitHub API rate limit hit" in out
