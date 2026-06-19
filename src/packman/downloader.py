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
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

_CACHE_DIR = Path.home() / ".local/share/packman/downloads"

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


def _http_get(api_url, headers=None):
    h = {"User-Agent": "packman"}
    if headers:
        h.update(headers)
    if "api.github.com" in api_url:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            h["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(api_url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        exc.msg = f"{exc.msg} (URL: {api_url})"
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, str):
            exc.reason = f"{exc.reason} (URL: {api_url})"
        raise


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


def _fetch_github_release(owner, repo, version):
    gh = {"Accept": "application/vnd.github+json"}
    base = f"https://api.github.com/repos/{owner}/{repo}/releases"
    if version == "latest":
        return _normalize_github_release(_http_get(f"{base}/latest", gh))
    for tag in (
        [version, f"v{version}"]
        if not version.startswith("v")
        else [version, version[1:]]
    ):
        try:
            return _normalize_github_release(_http_get(f"{base}/tags/{tag}", gh))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
    raise ValueError(f"Release {version!r} not found for {owner}/{repo}")


def _fetch_gitlab_release(host, namespace, project, version):
    encoded = urllib.parse.quote(f"{namespace}/{project}", safe="")
    base = f"https://{host}/api/v4/projects/{encoded}/releases"
    if version == "latest":
        try:
            return _normalize_gitlab_release(_http_get(f"{base}/permalink/latest"))
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 403):
                raise
            releases = _http_get(f"{base}?per_page=1&order_by=released_at&sort=desc")
            if not releases:
                raise ValueError(f"No releases found for {namespace}/{project}")
            return _normalize_gitlab_release(releases[0])
    for tag in (
        [version, f"v{version}"]
        if not version.startswith("v")
        else [version, version[1:]]
    ):
        try:
            return _normalize_gitlab_release(
                _http_get(f"{base}/{urllib.parse.quote(tag, safe='')}")
            )
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
    raise ValueError(f"Release {version!r} not found for {namespace}/{project}")


def _fetch_release(platform, host, namespace, project, version):
    if platform == "github":
        return _fetch_github_release(namespace, project, version)
    return _fetch_gitlab_release(host, namespace, project, version)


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
    req = urllib.request.Request(url, headers={"User-Agent": "packman"})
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
    info = _fetch_release(platform, host, namespace, project, version_req)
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
