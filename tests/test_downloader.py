"""Tests for packman downloader and release metadata caching."""

import json
from pathlib import Path
import re
import urllib.error
from unittest import mock
from packman.downloader import (
    _load_cached_release,
    _save_cached_release,
    _fetch_github_release,
    _parse_releases_url,
    _fetch_tailscale_release,
    fetch_source_build,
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


def test_parse_releases_url_tailscale():
    """Test parsing pkgs.tailscale.com URLs."""
    assert _parse_releases_url("https://pkgs.tailscale.com/stable") == (
        "tailscale",
        "pkgs.tailscale.com",
        "stable",
        "tailscale",
    )
    assert _parse_releases_url("https://pkgs.tailscale.com/unstable/") == (
        "tailscale",
        "pkgs.tailscale.com",
        "unstable",
        "tailscale",
    )
    assert _parse_releases_url("pkgs.tailscale.com/stable/?mode=json") == (
        "tailscale",
        "pkgs.tailscale.com",
        "stable",
        "tailscale",
    )


def test_fetch_tailscale_release(tmp_path):
    """Test fetching and caching Tailscale releases."""
    manifest = {
        "Version": "1.102.4",
        "Tarballs": {
            "amd64": "tailscale_1.102.4_amd64.tgz",
            "arm64": "tailscale_1.102.4_arm64.tgz",
        },
    }

    cache_dir = tmp_path / "releases"
    with mock.patch("packman.downloader._RELEASES_CACHE_DIR", cache_dir):
        with mock.patch(
            "packman.downloader._http_get", return_value=(manifest, "etag1", False)
        ):
            res = _fetch_tailscale_release("stable", "latest")
            assert res["tag_name"] == "v1.102.4"
            assert len(res["assets"]) == 2
            assert res["assets"][0]["browser_download_url"] == (
                "https://pkgs.tailscale.com/stable/tailscale_1.102.4_amd64.tgz"
            )

            # Specific older version
            res_old = _fetch_tailscale_release("stable", "1.98.0")
            assert res_old["tag_name"] == "v1.98.0"
            assert any(
                a["name"] == "tailscale_1.98.0_arm64.tgz" for a in res_old["assets"]
            )


def test_fetch_github_release_tailscale_fallback(tmp_path):
    """Test GitHub release fallback to Tailscale manifest when assets list is empty."""
    cache_dir = tmp_path / "releases"
    github_payload = {"tag_name": "v1.102.4", "assets": []}
    tailscale_manifest = {
        "Version": "1.102.4",
        "Tarballs": {
            "arm64": "tailscale_1.102.4_arm64.tgz",
        },
    }

    def fake_http_get(url, headers=None, cached_etag=None):
        del headers, cached_etag
        if "api.github.com" in url:
            return github_payload, "etag_gh", False
        if "pkgs.tailscale.com" in url:
            return tailscale_manifest, "etag_ts", False
        raise ValueError(f"Unexpected url: {url}")

    with mock.patch("packman.downloader._RELEASES_CACHE_DIR", cache_dir):
        with mock.patch("packman.downloader._http_get", side_effect=fake_http_get):
            res = _fetch_github_release("tailscale", "tailscale", "latest")
            assert res["tag_name"] == "v1.102.4"
            assert len(res["assets"]) == 1
            assert res["assets"][0]["name"] == "tailscale_1.102.4_arm64.tgz"


def test_fetch_source_build(tmp_path):
    """Test fetch_source_build command execution, placeholder replacement, and file extraction."""
    cache_dir = tmp_path / "cache"
    source_cfg = {
        "url": "https://github.com/example/mytool",
        "version": "v2.0.0",
        "build": "mkdir -p {output_dir} && echo 'binary-{version}-{arch}' > {output_dir}/mytool",
        "files": {"mytool": "/usr/bin/mytool"},
    }

    with mock.patch("packman.downloader._CACHE_DIR", cache_dir / "downloads"):
        with mock.patch("subprocess.run") as mock_sub:
            # Simulate git repo exists and build command succeeds
            repo_dir = cache_dir / "sources" / "github.com" / "example" / "mytool"
            repo_dir.mkdir(parents=True, exist_ok=True)
            (repo_dir / ".git").mkdir()

            def fake_run(cmd, *args, **kwargs):
                del args, kwargs
                if isinstance(cmd, str) and "{output_dir}" not in cmd:
                    # Execute the real echo command for the test
                    # Extract the output_dir from the command string
                    m = re.search(r"echo '([^']+)' > ([^\s]+)", cmd)
                    if m:
                        content, target = m.group(1), m.group(2)
                        p = Path(target)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(content, encoding="utf-8")
                return mock.MagicMock(returncode=0)

            mock_sub.side_effect = fake_run

            files, tag = fetch_source_build(source_cfg, pkg_arch="arm64")
            assert tag == "v2.0.0"
            assert "usr/bin/mytool" in files
            assert b"binary-2.0.0-arm64" in files["usr/bin/mytool"]

            # Subsequent call should use build_cache
            files_cached, tag_cached = fetch_source_build(source_cfg, pkg_arch="arm64")
            assert tag_cached == "v2.0.0"
            assert "usr/bin/mytool" in files_cached
