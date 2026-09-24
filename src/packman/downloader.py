"""GitHub/GitLab releases binary downloader for packman."""

# NOTE: For APK-package downloads (apk_source config key), see fetch_apk_package()
# at the bottom of this module.  APKs are treated as tar.gz archives whose inner
# data.tar.gz holds the installed file tree.

# pylint: disable=raise-missing-from,subprocess-run-check,too-many-locals

import bz2
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

_CACHE_DIR = Path.home() / ".local/share/packman/downloads"
_RELEASES_CACHE_DIR = Path.home() / ".local/share/packman/cache/releases"
_RELEASE_METADATA_TTL = 86400  # 24 hours for latest releases

# Maps packman/OpenWrt architecture names to Go-style release asset names.
# Vendor-qualified variants (e.g. "aarch64_cortex-a53") are handled via
# prefix matching in _resolve_arch, so only canonical base names are listed.
_ARCH_MAP_GO = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "i386": "386",
    "i686": "386",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7": "arm",
    "armv7l": "arm",
    "arm": "arm",
    "mips": "mips",
    "mipsel": "mipsle",
    "mips64": "mips64",
    "mips64el": "mips64le",
    "riscv64": "riscv64",
    "s390x": "s390x",
    "ppc64": "ppc64",
    "ppc64le": "ppc64le",
}

# Maps to Linux/Alpine-style arch names (used e.g. by GitLab apk-tools releases).
# Set arch_style = "linux" in github_release to use this map.
_ARCH_MAP_LINUX = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "i386": "x86",
    "i686": "x86",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "armv7": "armv7",
    "armv7l": "armv7",
    "arm": "armhf",
    "mips": "mips",
    "mipsel": "mipsel",
    "mips64": "mips64",
    "mips64el": "mips64el",
    "riscv64": "riscv64",
    "s390x": "s390x",
    "ppc64": "ppc64",
    "ppc64le": "ppc64le",
}


def _resolve_arch(pkg_arch, release_cfg):
    """Return the value to substitute for {arch} in asset patterns.

    Priority: explicit 'arch' key in release_cfg > arch map lookup >
    vendor-qualified prefix match > pass through as-is.
    Returns None for architecture-independent packages ("all"/"noarch").

    arch_style (in release_cfg):
      "go"    (default) — Go-style names: amd64, arm64, 386, arm, …
      "linux"           — Linux/Alpine names: x86_64, aarch64, armv7, x86, …
    """
    if "arch" in release_cfg:
        return release_cfg["arch"]
    if not pkg_arch or pkg_arch in ("all", "noarch"):
        return None
    arch_map = (
        _ARCH_MAP_LINUX if release_cfg.get("arch_style") == "linux" else _ARCH_MAP_GO
    )
    if pkg_arch in arch_map:
        return arch_map[pkg_arch]
    # Handle vendor-qualified names: "aarch64_cortex-a53" → prefix "aarch64"
    for key, val in arch_map.items():
        if pkg_arch.startswith(key + "_") or pkg_arch.startswith(key + "-"):
            return val
    return pkg_arch  # unknown: pass through


# ---------------------------------------------------------------------------
# URL / release info helpers
# ---------------------------------------------------------------------------


def _parse_releases_url(url):
    """Parse a releases page URL and return (platform, host, namespace, project).

    Accepts:
      https://github.com/owner/repo/releases
      https://github.com/owner/repo
      owner/repo                              (GitHub shorthand)
      https://gitlab.com/group/proj/-/releases
      https://gitlab.example.com/group/sub/proj/-/releases
    """
    url = url.rstrip("/")
    # Strip /-/releases (GitLab) or /releases (GitHub/GitLab)
    url = re.sub(r"/-/releases$", "", url)
    url = re.sub(r"/releases$", "", url)

    if "pkgs.tailscale.com" in url:
        cleaned = (
            re.sub(r"^https?://", "", url).removeprefix("pkgs.tailscale.com").strip("/")
        )
        track = cleaned.split("/")[0] if cleaned else "stable"
        if not track or track.startswith("?"):
            track = "stable"
        return "tailscale", "pkgs.tailscale.com", track, "tailscale"

    if url.startswith("https://github.com/"):
        parts = url.removeprefix("https://github.com/").split("/")
        return "github", "github.com", parts[0], parts[1]

    m = re.match(r"https://([^/]+)/(.+)/([^/]+)$", url)
    if m:
        host = m.group(1)
        namespace = m.group(2)
        project = m.group(3)
        return "gitlab", host, namespace, project

    if "/" in url and not url.startswith("http"):
        owner, _, repo = url.partition("/")
        return "github", "github.com", owner, repo

    raise ValueError(f"Cannot parse releases URL: {url!r}")


def _http_get(api_url, headers=None, cached_etag=None):
    h = {"User-Agent": "packman"}
    if headers:
        h.update(headers)
    if "api.github.com" in api_url:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            h["Authorization"] = f"Bearer {token}"
    elif "gitlab.alpinelinux.org" in api_url:
        token = os.environ.get("ALPINE_GITLAB_PAT") or os.environ.get("GITLAB_TOKEN")
        if token:
            h["PRIVATE-TOKEN"] = token
    elif "gitlab" in api_url:
        token = os.environ.get("GITLAB_TOKEN") or os.environ.get("ALPINE_GITLAB_PAT")
        if token:
            h["PRIVATE-TOKEN"] = token
    if cached_etag:
        h["If-None-Match"] = cached_etag
    req = urllib.request.Request(api_url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            etag = resp.headers.get("ETag")
            return json.loads(resp.read()), etag, False
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, cached_etag, True
        exc.msg = f"{exc.msg} (URL: {api_url})"
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, str):
            exc.reason = f"{exc.reason} (URL: {api_url})"
        raise


def _load_cached_release(cache_file, is_latest, force):
    if not cache_file.exists() or force:
        return None, None
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            cached = json.load(f)
        cached_data = cached.get("data")
        cached_etag = cached.get("etag")
        mtime = cache_file.stat().st_mtime
        if not is_latest or (time.time() - mtime < _RELEASE_METADATA_TTL):
            return cached_data, cached_etag
        return None, cached_etag
    except (OSError, json.JSONDecodeError, KeyError):
        return None, None


def _save_cached_release(cache_file, data, etag=None):
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({"data": data, "etag": etag}, f)
    except (OSError, TypeError):
        pass


def _normalize_github_release(info):
    return {
        "tag_name": info["tag_name"],
        "assets": [
            {"name": a["name"], "browser_download_url": a["browser_download_url"]}
            for a in info.get("assets", [])
        ],
    }


def _normalize_gitlab_release(info):
    links = info.get("assets", {}).get("links", [])
    return {
        "tag_name": info["tag_name"],
        "assets": [
            {"name": lnk["name"], "browser_download_url": lnk["url"]} for lnk in links
        ],
    }


def _fallback_from_downloads(host, namespace, project):
    repo_downloads = _CACHE_DIR / host / namespace / project
    if not repo_downloads.exists():
        return None
    tag_dirs = [d for d in repo_downloads.iterdir() if d.is_dir()]
    if not tag_dirs:
        return None
    tag_dir = sorted(tag_dirs, key=lambda d: d.name)[-1]
    assets = [
        {"name": f.name, "browser_download_url": f"file://{f.resolve()}"}
        for f in tag_dir.iterdir()
        if f.is_file()
    ]
    if not assets:
        return None
    print(
        f"    [warning] Using locally cached assets for {namespace}/{project} ({tag_dir.name})."
    )
    return {"tag_name": tag_dir.name, "assets": assets}


def _read_fallback_cache(cache_file, exc, host=None, namespace=None, project=None):
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                fallback_data = json.load(f).get("data")
            if fallback_data:
                print(
                    f"    [warning] GitHub API rate limit hit ({exc.code}); "
                    "using cached release metadata."
                )
                return fallback_data
        except (OSError, json.JSONDecodeError):
            pass

    if host and namespace and project:
        from_downloads = _fallback_from_downloads(host, namespace, project)
        if from_downloads:
            return from_downloads

    raise exc


def _fetch_github_release(owner, repo, version, force=False):
    gh = {"Accept": "application/vnd.github+json"}
    base = f"https://api.github.com/repos/{owner}/{repo}/releases"
    is_latest = version == "latest"
    cache_file = _RELEASES_CACHE_DIR / "github" / owner / repo / f"{version}.json"

    cached_data, cached_etag = _load_cached_release(cache_file, is_latest, force)
    if cached_data is not None:
        return cached_data

    tags = (
        ["latest"]
        if is_latest
        else (
            [version, f"v{version}"]
            if not version.startswith("v")
            else [version, version[1:]]
        )
    )

    for tag in tags:
        url = f"{base}/latest" if tag == "latest" else f"{base}/tags/{tag}"
        try:
            body, etag, not_modified = _http_get(url, gh, cached_etag=cached_etag)
            if not_modified and cache_file.exists():
                try:
                    cache_file.touch()
                    with open(cache_file, "r", encoding="utf-8") as f:
                        return json.load(f).get("data")
                except (OSError, json.JSONDecodeError):
                    pass
            data = _normalize_github_release(body)
            if not data.get("assets") and owner == "tailscale" and repo == "tailscale":
                ts_data = _fetch_tailscale_release("stable", version, force=force)
                data["assets"] = ts_data["assets"]
            _save_cached_release(cache_file, data, etag)
            return data
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not is_latest:
                continue
            if exc.code in (403, 429):
                return _read_fallback_cache(
                    cache_file, exc, host="github.com", namespace=owner, project=repo
                )
            raise
    raise ValueError(f"Release {version!r} not found for {owner}/{repo}")


def _normalize_tailscale_manifest(manifest, track="stable"):
    version = manifest.get("TarballsVersion") or manifest.get("Version", "")
    tag = (
        f"v{version}"
        if version and not version.startswith("v")
        else (version or "latest")
    )
    assets = [
        {
            "name": filename,
            "browser_download_url": f"https://pkgs.tailscale.com/{track}/{filename}",
        }
        for filename in manifest.get("Tarballs", {}).values()
    ]
    return {"tag_name": tag, "assets": assets}


def _fetch_tailscale_release(track, version, force=False):
    is_latest = version == "latest"
    cache_file = (
        _RELEASES_CACHE_DIR
        / "tailscale"
        / "pkgs.tailscale.com"
        / track
        / f"{version}.json"
    )

    cached_data, cached_etag = _load_cached_release(cache_file, is_latest, force)
    if cached_data is not None:
        return cached_data

    url = f"https://pkgs.tailscale.com/{track}/?mode=json"
    try:
        body, etag, not_modified = _http_get(url, cached_etag=cached_etag)
        if not_modified and cache_file.exists():
            try:
                cache_file.touch()
                with open(cache_file, "r", encoding="utf-8") as f:
                    return json.load(f).get("data")
            except (OSError, json.JSONDecodeError):
                pass

        manifest_version = body.get("TarballsVersion") or body.get("Version", "")
        req_clean = version.lstrip("v")
        if is_latest or req_clean == manifest_version:
            data = _normalize_tailscale_manifest(body, track=track)
        else:
            tag = f"v{req_clean}"
            assets = [
                {
                    "name": f"tailscale_{req_clean}_{arch}.tgz",
                    "browser_download_url": (
                        f"https://pkgs.tailscale.com/{track}/tailscale_{req_clean}_{arch}.tgz"
                    ),
                }
                for arch in (
                    "386",
                    "amd64",
                    "arm",
                    "arm64",
                    "geode",
                    "mips",
                    "mips64",
                    "mips64le",
                    "mipsle",
                    "riscv64",
                )
            ]
            data = {"tag_name": tag, "assets": assets}

        _save_cached_release(cache_file, data, etag)
        return data
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            return _read_fallback_cache(
                cache_file,
                exc,
                host="pkgs.tailscale.com",
                namespace=track,
                project="tailscale",
            )
        raise


def _fetch_gitlab_release(host, namespace, project, version, force=False):
    encoded = urllib.parse.quote(f"{namespace}/{project}", safe="")
    base = f"https://{host}/api/v4/projects/{encoded}/releases"
    is_latest = version == "latest"
    cache_file = (
        _RELEASES_CACHE_DIR / "gitlab" / host / namespace / project / f"{version}.json"
    )

    cached_data, _ = _load_cached_release(cache_file, is_latest, force)
    if cached_data is not None:
        return cached_data

    if version == "latest":
        try:
            body, _, _ = _http_get(f"{base}/permalink/latest")
            data = _normalize_gitlab_release(body)
            _save_cached_release(cache_file, data)
            return data
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                return _read_fallback_cache(
                    cache_file, exc, host=host, namespace=namespace, project=project
                )
            if exc.code != 404:
                raise
            releases, _, _ = _http_get(
                f"{base}?per_page=1&order_by=released_at&sort=desc"
            )
            if not releases:
                raise ValueError(f"No releases found for {namespace}/{project}")
            data = _normalize_gitlab_release(releases[0])
            _save_cached_release(cache_file, data)
            return data
    for tag in (
        [version, f"v{version}"]
        if not version.startswith("v")
        else [version, version[1:]]
    ):
        try:
            body, _, _ = _http_get(f"{base}/{urllib.parse.quote(tag, safe='')}")
            data = _normalize_gitlab_release(body)
            _save_cached_release(cache_file, data)
            return data
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                return _read_fallback_cache(
                    cache_file, exc, host=host, namespace=namespace, project=project
                )
            if exc.code != 404:
                raise
    raise ValueError(f"Release {version!r} not found for {namespace}/{project}")


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _fetch_release(platform, host, namespace, project, version, force=False):
    if platform == "github":
        return _fetch_github_release(namespace, project, version, force=force)
    if platform == "tailscale":
        return _fetch_tailscale_release(namespace, version, force=force)
    return _fetch_gitlab_release(host, namespace, project, version, force=force)


# ---------------------------------------------------------------------------
# Asset matching
# ---------------------------------------------------------------------------


def _expand_pattern(pattern, version_no_v, tag, arch):
    return (
        pattern.replace("{version}", version_no_v)
        .replace("{tag}", tag)
        .replace("{arch}", arch or "")
    )


def _pattern_to_regex(pattern, version_no_v, tag, arch):
    subs = {"version": version_no_v, "tag": tag, "arch": arch or ""}
    parts = re.split(r"(\{[^}]+\})", pattern)
    result = []
    for part in parts:
        m = re.fullmatch(r"\{(\w+)\}", part)
        result.append(re.escape(subs.get(m.group(1), part)) if m else re.escape(part))
    return re.compile("".join(result))


def _match_asset(assets, pattern, version_no_v, tag, arch=None):
    """Find the asset whose name matches the pattern after placeholder substitution."""
    expanded = _expand_pattern(pattern, version_no_v, tag, arch)
    for asset in assets:
        if asset["name"] == expanded:
            return asset
    regex = _pattern_to_regex(pattern, version_no_v, tag, arch)
    for asset in assets:
        if regex.fullmatch(asset["name"]):
            return asset
    available = [a["name"] for a in assets]
    raise ValueError(
        f"No asset matching {pattern!r} (tried {expanded!r}). "
        f"Available: {available}"
    )


def _find_asset_by_name(assets, name):
    for asset in assets:
        if asset["name"] == name:
            return asset
    return None


def _find_cert_asset(assets, asset_name):
    """Find the cosign certificate asset for asset_name.

    Tries two naming conventions:
      Standard:  asset_name + ".pem"   (e.g. "foo.deb.pem")
      Stripped:  strip archive extension, then + ".pem"
                 (e.g. "foo.tar.gz" → "foo.pem", used by caddy)
    """
    cert = _find_asset_by_name(assets, asset_name + ".pem")
    if cert:
        return cert
    for ext in (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tgz", ".zip"):
        if asset_name.endswith(ext):
            cert = _find_asset_by_name(assets, asset_name[: -len(ext)] + ".pem")
            if cert:
                return cert
    return None


# ---------------------------------------------------------------------------
# Download & extraction
# ---------------------------------------------------------------------------


def _download(url):
    headers = {"User-Agent": "packman"}
    if "api.github.com" in url or "github.com" in url:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif "gitlab.alpinelinux.org" in url:
        token = os.environ.get("ALPINE_GITLAB_PAT") or os.environ.get("GITLAB_TOKEN")
        if token:
            headers["PRIVATE-TOKEN"] = token
    elif "gitlab" in url:
        token = os.environ.get("GITLAB_TOKEN") or os.environ.get("ALPINE_GITLAB_PAT")
        if token:
            headers["PRIVATE-TOKEN"] = token
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        exc.msg = f"{exc.msg} (URL: {url})"
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, str):
            exc.reason = f"{exc.reason} (URL: {url})"
        raise


def _member_matches(name, requested):
    """Return True if an archive member name satisfies the requested path spec."""
    if name == requested:
        return True
    if "/" not in requested and name.split("/")[-1] == requested:
        return True
    if "/" in requested and name.endswith("/" + requested):
        return True
    return False


def _extract_files_from_archive(data, file_requests):
    """Extract files from a tar/zip archive in a single pass.

    file_requests: {archive_path_or_basename: stripped_install_path}
    Returns:       {stripped_install_path: bytes}

    Matching rules (in order):
      1. Exact member name  ("caddy-v2/bin/caddy")
      2. Basename match     ("caddy"  →  any member whose basename is "caddy")
      3. Suffix match       ("bin/caddy"  →  member ending in "/bin/caddy")
    """
    remaining = dict(file_requests)
    result = {}

    def _consume(member_name, read_fn):
        for req, install in list(remaining.items()):
            if _member_matches(member_name, req):
                result[install] = read_fn()
                del remaining[req]
                return

    if tarfile.is_tarfile(io.BytesIO(data)):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                _consume(member.name, lambda m=member, tf=tf: tf.extractfile(m).read())
                if not remaining:
                    break
        if remaining:
            raise ValueError(f"Files not found in tar archive: {list(remaining)}")
        return result

    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                _consume(name, lambda n=name, zf=zf: zf.read(n))
                if not remaining:
                    break
        if remaining:
            raise ValueError(f"Files not found in zip archive: {list(remaining)}")
        return result

    raise ValueError("Unrecognized archive format (expected .tar.gz/.tar.bz2/.zip)")


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


def _verify_cosign(asset_data, sig_data, cert_data, owner, repo):
    """Verify a cosign (Sigstore keyless) signature.

    Uses 'cosign verify-blob' with the GitHub Actions OIDC issuer and the
    workflow repository derived from the release URL.  Warns and skips if
    cosign is not installed.  Raises ValueError on verification failure.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        (tmpdir / "asset").write_bytes(asset_data)
        (tmpdir / "asset.sig").write_bytes(sig_data)
        (tmpdir / "asset.pem").write_bytes(cert_data)
        try:
            result = subprocess.run(
                [
                    "cosign",
                    "verify-blob",
                    "--certificate",
                    str(tmpdir / "asset.pem"),
                    "--signature",
                    str(tmpdir / "asset.sig"),
                    "--certificate-github-workflow-repository",
                    f"{owner}/{repo}",
                    "--certificate-oidc-issuer",
                    "https://token.actions.githubusercontent.com",
                    str(tmpdir / "asset"),
                ],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            print("    Warning: cosign not found, skipping signature verification")
            return
        if result.returncode != 0:
            raise ValueError(
                f"Cosign signature verification failed:\n{result.stderr.strip()}"
            )
        print("    Signature verified (cosign)")


# ---------------------------------------------------------------------------
# Caching helper
# ---------------------------------------------------------------------------


def _download_cached(url, cache_path, force=False, label=None):
    """Download *url* to *cache_path*, skipping the network if already cached.

    label: human-readable name shown in progress messages (defaults to the
           last component of the URL path).
    Returns the raw bytes of the (possibly cached) download.
    """
    name = label or url.split("/")[-1] or url
    if cache_path.exists() and not force:
        print(f"    Using cached {name}")
        return cache_path.read_bytes()
    print(f"    Downloading {name}...")
    data = _download(url)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(data)
    return data


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def fetch_release_tag(url, version_req="latest", force=False):
    """Fetches the release tag for a given releases URL without downloading assets."""
    platform, host, namespace, project = _parse_releases_url(url)
    info = _fetch_release(platform, host, namespace, project, version_req, force=force)
    return info["tag_name"].lstrip("v")


def fetch_github_binary(release_cfg, pkg_arch=None, force=False):
    """Download files from a GitHub or GitLab release entry.

    release_cfg keys:
      url      - Releases page URL (GitHub or GitLab) or 'owner/repo' shorthand
      asset    - asset filename pattern; supports {version}, {tag}, {arch} placeholders
      version  - (optional) release tag or 'latest' (default: 'latest')
      arch     - (optional) explicit architecture string, overrides pkg_arch mapping

      File selection (pick one):
        files   - dict {archive_path: install_path} to repack multiple files from
                  the archive; keys are matched by exact path, basename, or suffix
        extract - single archive entry to extract (requires 'install' key)
        install - used alone when the asset itself is the binary (no archive)

    Signature verification (GitHub only):
      If the release contains '{asset}.sig' and '{asset}.pem' assets they are
      treated as a cosign (Sigstore keyless) signature pair and verified
      automatically before the download is cached.

    Returns (files_dict, resolved_tag) where files_dict is
    {stripped_install_path: bytes} ready to merge into data_files.
    """
    platform, host, namespace, project = _parse_releases_url(release_cfg["url"])
    version_req = release_cfg.get("version", "latest")
    arch = _resolve_arch(pkg_arch, release_cfg)

    print(f"    Fetching release info: {namespace}/{project} ({version_req})...")
    info = _fetch_release(platform, host, namespace, project, version_req, force=force)
    tag = info["tag_name"]
    version_no_v = tag.lstrip("v")

    asset = _match_asset(info["assets"], release_cfg["asset"], version_no_v, tag, arch)
    asset_name = asset["name"]
    asset_url = asset["browser_download_url"]

    # Cosign signature pair (GitHub only — GitLab uses different signing)
    sig_asset = _find_asset_by_name(info["assets"], asset_name + ".sig")
    cert_asset = _find_cert_asset(info["assets"], asset_name)

    cache_path = _CACHE_DIR / host / namespace / project / tag / asset_name
    if cache_path.exists() and not force:
        print(f"    Using cached {asset_name} ({tag})")
        data = cache_path.read_bytes()
    else:
        print(f"    Downloading {asset_name} ({tag})...")
        data = _download(asset_url)

        if sig_asset and cert_asset:
            print("    Downloading signature and certificate for verification...")
            sig_data = _download(sig_asset["browser_download_url"])
            cert_data = _download(cert_asset["browser_download_url"])
            _verify_cosign(data, sig_data, cert_data, namespace, project)

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(data)

    if asset_name.endswith(".bz2"):
        data = bz2.decompress(data)

    files_cfg = release_cfg.get("files")
    if files_cfg:
        requests = {src: dst.lstrip("/") for src, dst in files_cfg.items()}
        return _extract_files_from_archive(data, requests), tag

    if "extract" in release_cfg:
        install = release_cfg["install"].lstrip("/")
        return _extract_files_from_archive(data, {release_cfg["extract"]: install}), tag

    install = release_cfg["install"].lstrip("/")
    return {install: data}, tag


def fetch_apk_package(apk_source_cfg, force=False):
    """Download an APK file from an arbitrary URL, cache it, and extract files.

    apk_source_cfg keys:
      url     - Direct URL of the .apk file to download.

      File selection (pick one):
        files   - dict {archive_member: install_path} to extract multiple files.
                  Keys are matched by exact path, basename, or suffix inside the
                  APK's data.tar.gz layer (same rules as _extract_files_from_archive).
        extract - Single archive member to extract (requires 'install' key).
        install - Required when using 'extract'; destination path in the package.

    APK packages are a concatenation of two gzip streams:
      control.tar.gz  (metadata / scripts)
      data.tar.gz     (installed file tree)
    We skip the control stream and extract from the data stream only.

    Downloads are cached at:
      ~/.local/share/packman/downloads/apk-packages/<host>/<url-path>
    Pass force=True (CLI --force) to bypass the cache.

    Returns {stripped_install_path: bytes} ready to merge into data_files.
    """
    url = apk_source_cfg["url"]

    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc or "_"
    # Use the full URL path as the cache sub-path (drop the leading '/')
    rel = parsed.path.lstrip("/")
    cache_path = _CACHE_DIR / "apk-packages" / host / rel

    data = _download_cached(url, cache_path, force=force)

    # APKs are two concatenated gzip streams.  The first is control.tar.gz;
    # Find the byte offset of the second gzip stream by locating the magic
    # bytes after the first stream ends.  gzip.decompress stops at the first
    # stream; we need the raw offset.
    #
    # Walk the raw bytes looking for the second \x1f\x8b magic.
    offset = data.find(b"\x1f\x8b", 2)  # skip the first header
    if offset == -1:
        raise ValueError(f"APK at {url!r} has no second gzip stream (data.tar.gz)")
    data_gz = data[offset:]

    files_cfg = apk_source_cfg.get("files")
    if files_cfg:
        requests = {src: dst.lstrip("/") for src, dst in files_cfg.items()}
        return _extract_files_from_archive(data_gz, requests)

    if "extract" in apk_source_cfg:
        install = apk_source_cfg["install"].lstrip("/")
        return _extract_files_from_archive(
            data_gz, {apk_source_cfg["extract"]: install}
        )

    raise ValueError(
        "apk_source requires either 'files' dict or 'extract'+'install' keys"
    )


def fetch_source_build(source_cfg, pkg_arch=None, force=False):
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """Clone a git repository, execute build command, and extract output files.

    source_cfg keys:
      url        - Git repository URL (GitHub/GitLab/generic git)
      version    - (optional) tag/commit/branch or 'latest' (default: 'latest')
      build      - shell build command(s) to execute in repository root
      files      - dict {output_file_or_relative_path: install_path}
      extract    - (optional) single binary to extract (requires 'install')
      install    - (optional) destination path when using 'extract'
      arch       - (optional) explicit architecture string

    Placeholders supported in 'build' and 'files':
      {arch}     - package architecture
      {go_arch}  - Go architecture (e.g. arm64, amd64, arm, 386)
      {goarch}   - alias for {go_arch}
      {version}  - tag without 'v' prefix
      {tag}      - full tag name
      {output_dir} - absolute path to temporary staging output directory

    Returns (files_dict, resolved_tag) where files_dict is
    {stripped_install_path: bytes}.
    """
    url = source_cfg["url"]
    _, host, namespace, project = _parse_releases_url(url)
    version_req = source_cfg.get("version", "latest")

    if version_req == "latest":
        try:
            tag_no_v = fetch_release_tag(url, version_req="latest", force=force)
            tag = f"v{tag_no_v}"
        except Exception:  # pylint: disable=broad-except
            tag = "latest"
    else:
        tag = version_req

    version_no_v = tag.lstrip("v")
    arch = _resolve_arch(pkg_arch, source_cfg)
    go_arch = _ARCH_MAP_GO.get(pkg_arch, pkg_arch) if pkg_arch else (arch or "amd64")

    build_cache_dir = (
        _CACHE_DIR.parent
        / "build_cache"
        / host
        / namespace
        / project
        / tag
        / (arch or "all")
    )
    if not force and build_cache_dir.exists():
        files_cfg = source_cfg.get("files")
        if files_cfg:
            cached_files = {}
            all_found = True
            for _, dst in files_cfg.items():
                cache_file = build_cache_dir / dst.lstrip("/")
                if cache_file.exists():
                    cached_files[dst.lstrip("/")] = cache_file.read_bytes()
                else:
                    all_found = False
                    break
            if all_found:
                print(f"    Using cached source build ({tag}, {arch or 'all'})")
                return cached_files, tag
        elif "extract" in source_cfg and "install" in source_cfg:
            cache_file = build_cache_dir / source_cfg["install"].lstrip("/")
            if cache_file.exists():
                print(f"    Using cached source build ({tag}, {arch or 'all'})")
                return {source_cfg["install"].lstrip("/"): cache_file.read_bytes()}, tag

    repo_dir = _CACHE_DIR.parent / "sources" / host / namespace / project
    repo_dir.parent.mkdir(parents=True, exist_ok=True)

    if not (repo_dir / ".git").exists():
        print(f"    Cloning source repository {url}...")
        subprocess.run(
            ["git", "clone", "--depth", "1", url, str(repo_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
    else:
        subprocess.run(
            ["git", "fetch", "--tags"],
            cwd=repo_dir,
            check=False,
            capture_output=True,
            text=True,
        )

    if tag != "latest":
        subprocess.run(
            ["git", "checkout", tag],
            cwd=repo_dir,
            check=False,
            capture_output=True,
            text=True,
        )

    with tempfile.TemporaryDirectory() as tmp_out:
        output_dir_path = Path(tmp_out)
        raw_cmd = source_cfg.get("build") or source_cfg.get("command", "")
        if isinstance(raw_cmd, list):
            raw_cmd = " && \\\n".join(raw_cmd)
        build_cmd = (
            raw_cmd.replace("{version}", version_no_v)
            .replace("{tag}", tag)
            .replace("{arch}", arch or "")
            .replace("{go_arch}", go_arch or "")
            .replace("{goarch}", go_arch or "")
            .replace("{output_dir}", str(output_dir_path))
        )

        print(f"    [source-build] {build_cmd}")
        res = subprocess.run(build_cmd, shell=True, cwd=repo_dir, check=False)
        if res.returncode != 0:
            raise RuntimeError(
                f"Source build failed (exit {res.returncode}): {build_cmd}"
            )

        files_dict = {}
        files_cfg = source_cfg.get("files")
        if files_cfg:
            for src, dst in files_cfg.items():
                expanded_src = (
                    src.replace("{output_dir}", str(output_dir_path))
                    .replace("{version}", version_no_v)
                    .replace("{tag}", tag)
                    .replace("{arch}", arch or "")
                )
                file_path = output_dir_path / expanded_src
                if not file_path.exists():
                    file_path = repo_dir / expanded_src
                if not file_path.exists():
                    raise FileNotFoundError(
                        f"Built file {expanded_src} not found in {output_dir_path} or {repo_dir}"
                    )
                files_dict[dst.lstrip("/")] = file_path.read_bytes()
        elif "extract" in source_cfg and "install" in source_cfg:
            src = source_cfg["extract"]
            dst = source_cfg["install"].lstrip("/")
            file_path = output_dir_path / src
            if not file_path.exists():
                file_path = repo_dir / src
            if not file_path.exists():
                raise FileNotFoundError(
                    f"Built file {src} not found in {output_dir_path} or {repo_dir}"
                )
            files_dict[dst] = file_path.read_bytes()

        # Save to build cache
        build_cache_dir.mkdir(parents=True, exist_ok=True)
        for rel_dst, content in files_dict.items():
            cache_file = build_cache_dir / rel_dst
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(content)

        return files_dict, tag
