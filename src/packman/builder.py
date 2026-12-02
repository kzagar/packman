"""Packager logic for DEB and IPK."""

import platform
import sys
import time
import urllib.request
import json
from pathlib import Path
import tarfile
import io
import os
import subprocess
import tempfile
import shutil


from .utils import (
    to_unix,
    create_tar_from_buffer,
    create_ar_archive,
    get_deterministic_schedule,
)


def _apk_static_candidates():
    """Yield candidate paths for a bundled apk.static binary."""
    # Next to the packman CLI script (e.g. ~/.local/bin/apk.static)
    yield Path(sys.argv[0]).resolve().parent / "apk.static"

    # Walk up from this file looking for tools/apk.static (source tree or
    # installed under /usr/share/packman/)
    p = Path(__file__).resolve()
    while p != p.parent:
        p = p.parent
        candidate = p / "tools" / "apk.static"
        if candidate.exists():
            yield candidate
            break  # stop at first hit so we don't walk the whole filesystem

    # XDG user data dir
    xdg = os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
    yield Path(xdg) / "packman" / "apk.static"


def _find_apk_tool_apktools(apk_tools_version=None):
    """Locate an apk-tools binary (apk.static or system apk).

    Search order: bundled candidates → PATH → auto-install.
    Auto-installs apk.static to ~/.local/share/packman/ if nothing is found.
    apk_tools_version: explicit version tag to download (e.g. 'v3.0.6'); None → fetch latest.
    Returns None only if auto-install also fails.
    """
    for candidate in _apk_static_candidates():
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)

    for path in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(path) / "apk"
        if candidate.exists() and os.access(candidate, os.X_OK):
            try:
                out = subprocess.check_output(
                    [str(candidate), "--version"], stderr=subprocess.DEVNULL
                )
                if b"apk-tools" in out:
                    return str(candidate)
            except (OSError, subprocess.SubprocessError):
                pass

    return _auto_install_apk_tool(version_override=apk_tools_version)


_APK_TOOLS_MIRROR_API = "https://api.github.com/repos/kzagar/apk-static-mirror/releases"
_APK_TOOLS_RELEASES_API = "https://gitlab.alpinelinux.org/api/v4/projects/5/releases"
_APK_TOOLS_FALLBACK_VERSION = "v3.0.6"
_APK_TOOLS_DOWNLOAD_URL = (
    "https://gitlab.alpinelinux.org/api/v4/projects/5/packages/generic"
    "/{version}/{arch}/apk.static"
)


def _fetch_latest_apk_tools_version():
    """Query the GitLab releases API for the latest apk-tools stable tag."""
    headers = {"User-Agent": "packman"}
    token = os.environ.get("ALPINE_GITLAB_PAT") or os.environ.get("GITLAB_TOKEN")
    if token:
        headers["PRIVATE-TOKEN"] = token
    req = urllib.request.Request(_APK_TOOLS_RELEASES_API, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            releases = json.loads(resp.read())
        # Filter for v3+ stable releases since apk-tools v2 lacks mkpkg/mkndx
        for rel in releases:
            tag = rel.get("tag_name", "")
            if tag.startswith("v3.") and not any(
                x in tag for x in ("alpha", "beta", "rc")
            ):
                return tag
    except Exception:  # pylint: disable=broad-except
        pass
    return None


_APK_TOOLS_ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "armv7l": "armv7",
    "armv6l": "armhf",
    "i386": "x86",
    "i686": "x86",
}


def _apk_tools_install_dir():
    xdg = os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
    return Path(xdg) / "packman"


def _download_from_github_mirror(arch, version_override=None):
    """Try downloading apk.static from the GitHub mirror release.

    Returns (version, data) on success, or None on failure.
    """
    headers = {"User-Agent": "packman", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    api_url = (
        f"{_APK_TOOLS_MIRROR_API}/tags/{version_override}"
        if version_override
        else f"{_APK_TOOLS_MIRROR_API}/latest"
    )
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            release = json.loads(resp.read())
        tag = release.get("tag_name", version_override or "latest")
        assets = {a["name"]: a["url"] for a in release.get("assets", [])}
        asset_url = assets.get(f"apk.static-{arch}") or (
            assets.get("apk.static") if arch == "x86_64" else None
        )
        if not asset_url:
            return None
        dl_headers = {**headers, "Accept": "application/octet-stream"}
        dl_req = urllib.request.Request(asset_url, headers=dl_headers)
        with urllib.request.urlopen(dl_req, timeout=60) as resp:
            return tag, resp.read()
    except Exception:  # pylint: disable=broad-except
        return None


def _auto_install_apk_tool(version_override=None):
    """Download apk.static for the host architecture and install it to the user data dir.

    version_override: explicit version tag (e.g. 'v3.0.6'); if None, fetches latest.
    Returns the path to the installed binary, or None on failure.
    """
    arch = _APK_TOOLS_ARCH_MAP.get(platform.machine().lower())
    if not arch:
        print(
            f"  [apk-tools] Unsupported host architecture: {platform.machine()}",
            flush=True,
        )
        return None

    install_path = _apk_tools_install_dir() / "apk.static"
    install_path.parent.mkdir(parents=True, exist_ok=True)

    effective_version = version_override or os.environ.get("PACKMAN_APK_TOOLS_VERSION")
    if mirror_result := _download_from_github_mirror(arch, effective_version):
        tag, data = mirror_result
        install_path.write_bytes(data)
        install_path.chmod(0o755)
        print(
            f"  [apk-tools] Installed {tag} ({arch}) from GitHub mirror to {install_path}",
            flush=True,
        )
        return str(install_path)

    version = (
        effective_version
        or _fetch_latest_apk_tools_version()
        or _APK_TOOLS_FALLBACK_VERSION
    )
    url = _APK_TOOLS_DOWNLOAD_URL.format(version=version, arch=arch)

    print(f"  [apk-tools] Downloading apk-tools {version} for {arch}...", flush=True)
    headers = {"User-Agent": "packman"}
    token = os.environ.get("ALPINE_GITLAB_PAT") or os.environ.get("GITLAB_TOKEN")
    if token:
        headers["PRIVATE-TOKEN"] = token
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            install_path.write_bytes(data)
            install_path.chmod(0o755)
            print(f"  [apk-tools] Installed to {install_path}", flush=True)
            return str(install_path)
        except Exception as exc:  # pylint: disable=broad-except
            if attempt == 2:
                print(f"  [apk-tools] Download failed: {exc}", flush=True)
                if install_path.exists():
                    install_path.unlink()
                return None
            time.sleep(1)
    return None


def _find_apk_tool_sdk(sdk_path=None):
    """Locate the apk binary inside an OpenWrt SDK.

    Checks --openwrt-sdk arg, then OPENWRT_SDK env var.
    Returns None if not found.
    """
    candidates = []
    if sdk_path:
        candidates.append(Path(sdk_path) / "staging_dir/host/bin/apk")
    sdk_env = os.environ.get("OPENWRT_SDK")
    if sdk_env:
        candidates.append(Path(sdk_env) / "staging_dir/host/bin/apk")
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def to_apk_version(version_str):
    """Converts a standard version string (e.g. with +timestamp or -revision)
    to a valid APK version string.
    """
    v = version_str
    # Standardize common suffixes
    for suffix in ["rc", "pre", "alpha", "beta", "patch"]:
        v = v.replace(f"-{suffix}", f"_{suffix}")

    # 1. Replace "+" with "-r" and remove any non-digits from the revision part
    if "+" in v:
        base, rev = v.split("+", 1)
        # Clean rev part to only digits
        rev_digits = "".join(c for c in rev if c.isdigit())
        if rev_digits:
            return f"{base}-r{rev_digits}"
        return base

    # 2. If it contains a hyphen, check if it matches -r<digits>
    if "-" in v:
        parts = v.rsplit("-", 1)
        base = parts[0]
        rev = parts[1]
        if rev.startswith("r") and rev[1:].isdigit():
            return f"{base}-{rev}"
        # Keep only digits for revision
        rev_digits = "".join(c for c in rev if c.isdigit())
        if rev_digits:
            return f"{base}-r{rev_digits}"
        return base

    return v


class PeriodicTask:
    """Represents a recurring task to be scheduled via cron or systemd."""

    def __init__(self, name, command, schedule=None):
        """Initializes task.

        schedule can be a dict or a string like 'deterministic-hourly'.
        """
        self.name = name
        self.command = command

        if isinstance(schedule, str) and schedule.startswith("deterministic-"):
            sched_type = schedule.split("-")[1]
            s = get_deterministic_schedule(name, sched_type=sched_type)
        else:
            s = schedule or {}

        self.schedule_min = s.get("min", "*")
        self.schedule_hour = s.get("hour", "*")
        self.schedule_day = s.get("day", "*")
        self.schedule_month = s.get("month", "*")
        self.schedule_dow = s.get("dow", "*")

    def get_cron_line(self, include_user=False):
        """Returns a standard crontab line for the task."""
        user_part = "root " if include_user else ""
        return (
            f"{self.schedule_min} {self.schedule_hour} {self.schedule_day} "
            f"{self.schedule_month} {self.schedule_dow} {user_part}{self.command}"
        )

    def get_systemd_timer(self):
        """Generates a systemd .timer file content."""
        # Simple heuristic for common schedules
        if self.schedule_min != "*" and all(
            x == "*"
            for x in [
                self.schedule_hour,
                self.schedule_day,
                self.schedule_month,
                self.schedule_dow,
            ]
        ):
            on_calendar = f"*-*-* *:{self.schedule_min}:00"
        elif all(x != "*" for x in [self.schedule_min, self.schedule_hour]) and all(
            x == "*"
            for x in [self.schedule_day, self.schedule_month, self.schedule_dow]
        ):
            on_calendar = f"*-*-* {self.schedule_hour}:{self.schedule_min}:00"
        else:
            on_calendar = "hourly"  # Fallback

        return f"""[Unit]
Description=Timer for {self.name}

[Timer]
OnCalendar={on_calendar}
Persistent=true

[Install]
WantedBy=timers.target
"""

    def get_systemd_service(self):
        """Generates a systemd .service file content."""
        return f"""[Unit]
Description={self.name} service

[Service]
Type=oneshot
# We use a wrapper or direct command
ExecStart={self.command}

[Install]
WantedBy=multi-user.target
"""


def _copy_payload_file(content, target):
    """Copies or writes a payload file/dir to the target destination ensuring Unix LF."""
    if isinstance(content, Path):
        if content.is_dir():
            shutil.copytree(content, target, dirs_exist_ok=True)
            for p in target.rglob("*"):
                if p.is_file():
                    converted = to_unix(p)
                    if isinstance(converted, str):
                        with open(p, "wb") as f:
                            f.write(converted.encode("utf-8"))
        else:
            converted = to_unix(content)
            if isinstance(converted, str):
                with open(target, "wb") as f:
                    f.write(converted.encode("utf-8"))
            else:
                shutil.copy2(content, target)
    elif isinstance(content, bytes):
        with open(target, "wb") as f:
            f.write(content)
    else:
        with open(target, "wb") as f:
            f.write(to_unix(str(content)).encode("utf-8"))


class BasePackager:
    """Base class for package builders."""

    # pylint: disable=too-few-public-methods

    def __init__(self, metadata, payload=None):
        """Initializes the packager."""
        self.metadata = metadata
        self.name = metadata.get("Package")
        self.version = metadata.get("Version")
        self.timestamp = metadata.get("_timestamp", int(time.time()))
        payload_data = payload or {}
        self.data_files = payload_data.get("data_files", {})
        self.conffiles = payload_data.get("conffiles", [])
        self.scripts = payload_data.get("scripts", {})
        self.periodic_tasks = payload_data.get("periodic_tasks", [])
        self.executable_patterns = payload_data.get("executables", [])
        self.sysupgrade = payload_data.get("sysupgrade", [])
        self.pyproject_path = payload_data.get("pyproject_path")

    def _is_rebuild_needed(self, output_path):
        """Checks if a rebuild is needed based on timestamps."""
        if not output_path.exists():
            return True

        output_mtime = output_path.stat().st_mtime

        # Check pyproject.toml
        if self.pyproject_path and self.pyproject_path.exists():
            if self.pyproject_path.stat().st_mtime > output_mtime:
                return True

        # Check data files
        for content in self.data_files.values():
            if isinstance(content, Path) and content.exists():
                if content.stat().st_mtime > output_mtime:
                    return True

        # Check scripts
        for content in self.scripts.values():
            if isinstance(content, Path) and content.exists():
                if content.stat().st_mtime > output_mtime:
                    return True

        return False

    def get_control_files(self, scripts):
        """Generates the common control files."""
        # Clean metadata from internal fields
        clean_metadata = {
            k: v for k, v in self.metadata.items() if not k.startswith("_")
        }
        control_content = "".join(f"{k}: {v}\n" for k, v in clean_metadata.items())
        control_files = {"control": control_content}
        if self.conffiles:
            control_files["conffiles"] = "\n".join(self.conffiles) + "\n"
        for script_name, script_content in scripts.items():
            control_files[script_name] = to_unix(script_content)
        return control_files


class DebPackager(BasePackager):
    """Builder for Debian (.deb) packages."""

    def _prepare_tasks(self, scripts, data_files):
        """Adds systemd units for periodic tasks."""
        postinst_parts = []
        prerm_parts = []

        for task in self.periodic_tasks:
            service_name = f"{task.name}.service"
            timer_name = f"{task.name}.timer"

            data_files[f"lib/systemd/system/{service_name}"] = to_unix(
                task.get_systemd_service()
            )
            data_files[f"lib/systemd/system/{timer_name}"] = to_unix(
                task.get_systemd_timer()
            )

            postinst_parts.append("systemctl daemon-reload >/dev/null 2>&1 || true")
            postinst_parts.append(
                f"systemctl enable {timer_name} >/dev/null 2>&1 || true"
            )
            postinst_parts.append(
                f"systemctl start {timer_name} >/dev/null 2>&1 || true"
            )
            prerm_parts.append(
                f"systemctl disable --now {timer_name} >/dev/null 2>&1 || true"
            )

        if postinst_parts:
            orig = scripts.get("postinst", "#!/bin/sh\n")
            scripts["postinst"] = orig + "\n" + "\n".join(postinst_parts) + "\nexit 0\n"
        if prerm_parts:
            orig = scripts.get("prerm", "#!/bin/sh\n")
            scripts["prerm"] = orig + "\n" + "\n".join(prerm_parts) + "\nexit 0\n"

    def build(self, force=False, output_dir=None):
        """Builds the Debian package."""
        arch = self.metadata.get("Architecture", "all")
        basename = f"{self.name}_{self.version}_{arch}.deb"
        output_path = Path(output_dir) / basename if output_dir else Path(basename)

        if not force and not self._is_rebuild_needed(output_path):
            return str(output_path), False

        if output_dir:
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        scripts = self.scripts.copy()
        data_files = self.data_files.copy()
        self._prepare_tasks(scripts, data_files)

        control_files = self.get_control_files(scripts)
        control_tgz = create_tar_from_buffer(
            control_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
        )
        data_tgz = create_tar_from_buffer(
            data_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
        )

        create_ar_archive(
            str(output_path),
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", control_tgz),
                ("data.tar.gz", data_tgz),
            ],
            mtime=self.timestamp,
        )
        return str(output_path), True


class IpkPackager(BasePackager):
    """Builder for OpenWrt (.ipk) packages."""

    def _prepare_tasks(self, scripts, data_files):
        """Adds postinst cron registration and uci-defaults for sysupgrade persistence."""
        postinst_parts = [scripts.get("postinst", "#!/bin/sh\n")]

        # Sysupgrade persistence via uci-defaults (only when there are files to persist)
        persist_files = sorted(list(set(self.sysupgrade + self.conffiles)))
        if persist_files:
            uci_name = f"99-packman-{self.name}"
            uci_path = f"etc/uci-defaults/{uci_name}"
            uci_lines = [
                "#!/bin/sh\n",
                "# Persist files across sysupgrade",
                f"for f in {' '.join(persist_files)}; do",
                "    if [ -f /etc/sysupgrade.conf ]; then",
                '        grep -qF "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf',
                "    fi",
                "done\n",
                f"rm -f /{uci_path}",
                "exit 0\n",
            ]
            data_files[uci_path] = "\n".join(uci_lines)
            postinst_parts.append(
                f"if [ -f /{uci_path} ]; then\n    sh /{uci_path}\nfi"
            )

        # Periodic tasks: register cron entries directly in postinst
        if self.periodic_tasks:
            for task in self.periodic_tasks:
                cron_line = task.get_cron_line(include_user=False)
                postinst_parts.append(
                    f'grep -qF "{task.command}" /etc/crontabs/root 2>/dev/null'
                    f' || echo "{cron_line}" >> /etc/crontabs/root'
                )
            postinst_parts.append("/etc/init.d/cron reload 2>/dev/null || true")

        postinst_parts.append("exit 0")
        scripts["postinst"] = "\n".join(postinst_parts) + "\n"

        # prerm: remove cron entries
        prerm_parts = []
        for task in self.periodic_tasks:
            prerm_parts.append(
                f"sed -i '\\|{task.command}|d' /etc/crontabs/root 2>/dev/null || true"
            )
        if prerm_parts:
            prerm_parts.append("/etc/init.d/cron reload 2>/dev/null || true")
            orig_prerm = scripts.get("prerm", "#!/bin/sh\n")
            scripts["prerm"] = orig_prerm + "\n" + "\n".join(prerm_parts) + "\nexit 0\n"

    def build(self, force=False, output_dir=None):
        """Builds the OpenWrt package."""
        arch = self.metadata.get("Architecture", "all")
        basename = f"{self.name}_{self.version}_{arch}.ipk"
        output_path = Path(output_dir) / basename if output_dir else Path(basename)

        if not force and not self._is_rebuild_needed(output_path):
            return str(output_path), False

        if output_dir:
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        scripts = self.scripts.copy()
        data_files = self.data_files.copy()
        self._prepare_tasks(scripts, data_files)

        control_files = self.get_control_files(scripts)
        control_tgz = create_tar_from_buffer(
            control_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
        )
        data_tgz = create_tar_from_buffer(
            data_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
        )

        with tarfile.open(str(output_path), "w:gz", format=tarfile.GNU_FORMAT) as ipk:
            for name, content in [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", control_tgz),
                ("data.tar.gz", data_tgz),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                info.mtime = self.timestamp
                ipk.addfile(info, io.BytesIO(content))
        return str(output_path), True


class ApkPackager(BasePackager):
    """Builder for Alpine/OpenWrt (.apk) packages."""

    def __init__(self, metadata, payload=None):
        super().__init__(metadata, payload)
        self.version = to_apk_version(self.version)
        # Calculate installed size
        installed_size = 0
        for content in self.data_files.values():
            if isinstance(content, Path):
                if content.exists():
                    installed_size += content.stat().st_size
            elif isinstance(content, bytes):
                installed_size += len(content)
            elif isinstance(content, str):
                installed_size += len(content.encode("utf-8"))
        self.installed_size = installed_size

    def _prepare_tasks(self, scripts, data_files):
        """Adds postinst cron registration and uci-defaults for sysupgrade persistence."""
        postinst_parts = [scripts.get("postinst", "#!/bin/sh\n")]

        # Sysupgrade persistence via uci-defaults
        persist_files = sorted(list(set(self.sysupgrade + self.conffiles)))
        if persist_files:
            uci_name = f"99-packman-{self.name}"
            uci_path = f"etc/uci-defaults/{uci_name}"
            uci_lines = [
                "#!/bin/sh\n",
                "# Persist files across sysupgrade",
                f"for f in {' '.join(persist_files)}; do",
                "    if [ -f /etc/sysupgrade.conf ]; then",
                '        grep -qF "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf',
                "    fi",
                "done\n",
                f"rm -f /{uci_path}",
                "exit 0\n",
            ]
            data_files[uci_path] = "\n".join(uci_lines)
            postinst_parts.append(
                f"if [ -f /{uci_path} ]; then\n    sh /{uci_path}\nfi"
            )

        # Periodic tasks: register cron entries directly in postinst
        if self.periodic_tasks:
            for task in self.periodic_tasks:
                cron_line = task.get_cron_line(include_user=False)
                postinst_parts.append(
                    f'grep -qF "{task.command}" /etc/crontabs/root 2>/dev/null'
                    f' || echo "{cron_line}" >> /etc/crontabs/root'
                )
            postinst_parts.append("/etc/init.d/cron reload 2>/dev/null || true")

        postinst_parts.append("exit 0")
        scripts["postinst"] = "\n".join(postinst_parts) + "\n"

        # prerm: remove cron entries
        prerm_parts = []
        for task in self.periodic_tasks:
            prerm_parts.append(
                f"sed -i '\\|{task.command}|d' /etc/crontabs/root 2>/dev/null || true"
            )
        if prerm_parts:
            prerm_parts.append("/etc/init.d/cron reload 2>/dev/null || true")
            orig_prerm = scripts.get("prerm", "#!/bin/sh\n")
            scripts["prerm"] = orig_prerm + "\n" + "\n".join(prerm_parts) + "\nexit 0\n"

    def get_control_files(self, scripts):
        """Generates the .PKGINFO and mapped scripts for APK."""
        lines = [
            f"pkgname = {self.name}",
            f"pkgver = {self.version}",
            f"pkgdesc = {self.metadata.get('Description', '')}",
            f"builddate = {self.timestamp}",
            f"packager = {self.metadata.get('Maintainer', 'Unknown')}",
            f"size = {self.installed_size}",
            f"arch = {self.metadata.get('Architecture', 'all')}",
        ]
        deps = self.metadata.get("Depends")
        if deps:
            for dep in deps.replace(",", " ").split():
                dep = dep.strip()
                if dep:
                    lines.append(f"depend = {dep}")

        control_content = "\n".join(lines) + "\n"
        control_files = {".PKGINFO": control_content}

        script_mapping = {
            "preinst": ".pre-install",
            "postinst": ".post-install",
            "prerm": ".pre-deinstall",
            "postrm": ".post-deinstall",
        }
        for script_name, script_content in scripts.items():
            dot_name = script_mapping.get(script_name, f".{script_name}")
            control_files[dot_name] = to_unix(script_content)

        return control_files

    def build(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        force=False,
        output_dir=None,
        builder="apk-tools",
        sdk_path=None,
        apk_tool_path=None,
        apk_tools_version=None,
    ):
        # pylint: disable=too-many-locals,too-many-statements,too-many-branches
        """Builds the APK package.

        builder: 'apk-tools' (default), 'sdk', or 'python'.
        sdk_path: path to OpenWrt SDK root (used only when builder='sdk').
        apk_tool_path: explicit path to the apk binary (overrides discovery for
                       'apk-tools' and 'sdk' builders; raises if not executable).

        Raises RuntimeError if builder is 'apk-tools' or 'sdk' and no tool is found.
        """
        arch = self.metadata.get("Architecture", "all")

        if builder == "python":
            apk_tool = None
        elif apk_tool_path:
            p = Path(apk_tool_path)
            if not p.exists() or not os.access(p, os.X_OK):
                raise RuntimeError(
                    f"apk tool not found or not executable: {apk_tool_path}"
                )
            apk_tool = str(p)
        elif builder == "sdk":
            apk_tool = _find_apk_tool_sdk(sdk_path=sdk_path)
            if apk_tool is None:
                raise RuntimeError(
                    "OpenWrt SDK apk tool not found. "
                    "Set --openwrt-sdk or OPENWRT_SDK, or use --apk-builder apk-tools."
                )
        else:  # apk-tools
            apk_tool = _find_apk_tool_apktools(apk_tools_version=apk_tools_version)
            if apk_tool is None:
                raise RuntimeError(
                    "apk-tools binary not found. Download apk.static from "
                    "https://gitlab.alpinelinux.org/alpine/apk-tools/-/releases "
                    "and place it next to the packman binary, in "
                    "~/.local/share/packman/, or add it to PATH. "
                    "Alternatively use --apk-tool PATH or --apk-builder python."
                )

        if apk_tool and arch == "all":
            arch = "noarch"

        basename = f"{self.name}_{self.version}_{arch}.apk"
        output_path = Path(output_dir) / basename if output_dir else Path(basename)

        if not force and not self._is_rebuild_needed(output_path):
            return str(output_path), False

        if output_dir:
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        scripts = self.scripts.copy()
        data_files = self.data_files.copy()
        self._prepare_tasks(scripts, data_files)

        if apk_tool:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_path = Path(tmp_dir)

                # 1. Create files root
                files_root = tmp_path / "root"
                files_root.mkdir()

                # Copy data files to files_root
                for rel_path, content in data_files.items():
                    target = files_root / rel_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _copy_payload_file(content, target)

                    # Set permissions (755 for executables/scripts, 644 for others)
                    is_executable = (
                        rel_path.startswith("usr/bin/")
                        or rel_path.startswith("usr/sbin/")
                        or rel_path.startswith("bin/")
                        or rel_path.startswith("sbin/")
                        or rel_path.startswith("etc/init.d/")
                        or rel_path.startswith("etc/uci-defaults/")
                        or rel_path.endswith(".sh")
                        or any(p in rel_path for p in self.executable_patterns)
                    )
                    target.chmod(0o755 if is_executable else 0o644)

                # 2. Write scripts to temp files
                script_args = []
                script_mapping = {
                    "preinst": ["pre-install", "pre-upgrade"],
                    "postinst": ["post-install", "post-upgrade"],
                    "prerm": ["pre-deinstall"],
                    "postrm": ["post-deinstall"],
                }
                for orig_name, target_names in script_mapping.items():
                    content = scripts.get(orig_name)
                    if content:
                        script_file = tmp_path / f"script_{orig_name}"
                        with open(script_file, "wb") as f:
                            f.write(to_unix(content).encode("utf-8"))
                        script_file.chmod(0o755)
                        for target_name in target_names:
                            script_args.extend(
                                ["--script", f"{target_name}:{script_file}"]
                            )

                # 3. Build info args
                info_args = [
                    "--info",
                    f"name:{self.name}",
                    "--info",
                    f"version:{self.version}",
                    "--info",
                    f"arch:{arch}",
                ]
                if self.metadata.get("Description"):
                    desc = self.metadata["Description"]
                    info_args.extend(["--info", f"description:{desc}"])
                if self.metadata.get("Maintainer"):
                    maint = self.metadata["Maintainer"]
                    info_args.extend(["--info", f"maintainer:{maint}"])
                if self.metadata.get("URL"):
                    info_args.extend(["--info", f"url:{self.metadata['URL']}"])
                if self.metadata.get("License"):
                    info_args.extend(["--info", f"license:{self.metadata['License']}"])

                deps = self.metadata.get("Depends")
                if deps:
                    dep_list = deps.replace(",", " ").split()
                    if dep_list:
                        info_args.extend(["--info", f"depends:{' '.join(dep_list)}"])

                # 4. Invoke apk mkpkg
                if platform.system() == "Windows":

                    def _to_wsl_path(p_val):
                        resolved = Path(p_val).resolve()
                        drive = resolved.drive.rstrip(":").lower()
                        posix_path = resolved.as_posix()[len(resolved.drive) :].lstrip(
                            "/"
                        )
                        return f"/mnt/{drive}/{posix_path}"

                    wsl_script_args = []
                    for i, arg in enumerate(script_args):
                        if i > 0 and script_args[i - 1] == "--script" and ":" in arg:
                            s_name, s_file = arg.split(":", 1)
                            wsl_script_args.append(f"{s_name}:{_to_wsl_path(s_file)}")
                        else:
                            wsl_script_args.append(arg)

                    cmd = [
                        "wsl",
                        "-d",
                        "Ubuntu",
                        "--",
                        _to_wsl_path(apk_tool),
                        "mkpkg",
                        *info_args,
                        *wsl_script_args,
                        "-F",
                        _to_wsl_path(files_root),
                        "-o",
                        _to_wsl_path(output_path),
                    ]
                else:
                    cmd = [
                        apk_tool,
                        "mkpkg",
                        *info_args,
                        *script_args,
                        "-F",
                        str(files_root),
                        "-o",
                        str(output_path),
                    ]
                try:
                    subprocess.check_call(cmd)
                    return str(output_path), True
                except subprocess.CalledProcessError as e:
                    print(f"apk mkpkg failed: {e}")
                    raise

        # Fallback to Python-based APK builder
        fallback_basename = f"{self.name}_{self.version}_all.apk"
        fallback_output_path = (
            Path(output_dir) / fallback_basename
            if output_dir
            else Path(fallback_basename)
        )

        control_files = self.get_control_files(scripts)
        control_tgz = create_tar_from_buffer(
            control_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            strip_padding=True,
        )
        data_tgz = create_tar_from_buffer(
            data_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
            strip_padding=True,
        )

        with open(fallback_output_path, "wb") as f:
            f.write(control_tgz)
            f.write(data_tgz)

        return str(fallback_output_path), True


class SpkPackager(BasePackager):
    """Builds Synology DSM (.spk) packages."""

    def _spk_version(self):
        """Format version for Synology INFO (MAJOR.MINOR.MICRO-BUILD, no '+')."""
        if "+" in self.version:
            base, build = self.version.split("+", 1)
            return f"{base}-{build.replace('.', '')}"
        return self.version

    def _build_info(self, pkg_name, arch, os_min_ver):
        """Build the Synology INFO metadata file."""
        info_lines = [
            f'package="{pkg_name}"',
            f'version="{self._spk_version()}"',
            f'description="{self.metadata.get("Description", "")}"',
            f'arch="{arch}"',
            f'maintainer="{self.metadata.get("Maintainer", "")}"',
            f'displayname="{self.metadata.get("DisplayName", pkg_name)}"',
            f'os_min_ver="{os_min_ver}"',
        ]
        if "start-stop-status" in self.scripts:
            info_lines.append('startstop="yes"')
        if self.metadata.get("Homepage"):
            info_lines.append(f'distributor_url="{self.metadata["Homepage"]}"')
        return ("\n".join(info_lines) + "\n").encode("utf-8")

    def build(  # pylint: disable=too-many-locals
        self,
        force=False,
        output_dir=None,
        os_min_ver="7.0-40000",
        run_as="package",
    ):
        """Build a Synology .spk package."""
        pkg_name = self.metadata["Package"]
        arch = self.metadata.get("Architecture", "noarch")
        out_dir = Path(output_dir) if output_dir else Path("build")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{pkg_name}_{self._spk_version()}_{arch}.spk"

        if out_path.exists() and not force:
            return str(out_path), False

        # 1. Build package.tgz (unpacked into /var/packages/<pkg>/target/)
        pkg_files = {k.lstrip("/"): v for k, v in self.data_files.items()}
        package_tgz = create_tar_from_buffer(
            pkg_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
        )

        # 2. Assemble outer .spk (uncompressed tar)
        spk_files = {
            "INFO": self._build_info(pkg_name, arch, os_min_ver),
            "package.tgz": package_tgz,
            "conf/privilege": (
                f'{{"defaults":{{"run-as":"{run_as}"}}}}\n'.encode("utf-8")
            ),
        }
        for s_name, s_content in self.scripts.items():
            spk_files[f"scripts/{s_name}"] = (
                s_content.encode("utf-8") if isinstance(s_content, str) else s_content
            )

        spk_tar = io.BytesIO()
        with tarfile.open(fileobj=spk_tar, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for rel_path, content in spk_files.items():
                ti = tarfile.TarInfo(name=rel_path)
                ti.size = len(content)
                ti.mtime = self.timestamp
                ti.mode = 0o755 if rel_path.startswith("scripts/") else 0o644
                tf.addfile(ti, io.BytesIO(content))

        out_path.write_bytes(spk_tar.getvalue())
        return str(out_path), True
