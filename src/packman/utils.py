"""Utility functions for packman."""

import datetime
import gzip
import hashlib
import io
import os
import re
import subprocess
import tarfile
import time
from pathlib import Path

import tomllib


def to_unix(content):
    """Converts line endings to LF and returns as string (or bytes/Path)."""
    if isinstance(content, Path):
        if content.is_file():
            try:
                with open(content, "rb") as f:
                    if b"\x00" not in f.read(1024):
                        with open(
                            content, "r", encoding="utf-8", errors="replace"
                        ) as tf:
                            return tf.read().replace("\r\n", "\n")
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        return content

    if isinstance(content, str):
        return content.replace("\r\n", "\n")
    if isinstance(content, bytes):
        if b"\x00" in content[:1024]:
            return content
        return content.replace(b"\r\n", b"\n")
    return content


def reset_tar_info(tarinfo):
    """Resets uid/gid and sets default permissions for tar entries."""
    tarinfo.uid = tarinfo.gid = 0
    tarinfo.uname = tarinfo.gname = "root"
    # Set permissions: 755 for directories and common executables, 644 for others
    if (
        tarinfo.isdir()
        or tarinfo.name.startswith("usr/bin/")
        or tarinfo.name.startswith("etc/init.d/")
        or "/dnsapi/" in tarinfo.name
        or ".sh" in tarinfo.name
    ):
        tarinfo.mode = 0o755
    else:
        tarinfo.mode = 0o644
    return tarinfo


def create_tar_from_buffer(
    files, mtime=None, executable_patterns=None, version=None, strip_padding=False
):
    """Creates a tar.gz in memory from a dict of {path: content_or_path}."""
    # pylint: disable=too-many-locals,too-many-statements,too-many-branches
    buffer = io.BytesIO()
    added_dirs = set()
    arc_mtime = mtime or int(time.time())
    patterns = executable_patterns or []

    def should_be_executable(path):
        """Checks if a path should have executable permissions."""
        return (
            path.startswith("usr/bin/")
            or path.startswith("usr/sbin/")
            or path.startswith("bin/")
            or path.startswith("sbin/")
            or path.startswith("data/data/com.termux/files/usr/bin/")
            or path.startswith("data/data/com.termux/files/usr/sbin/")
            or path.startswith("etc/init.d/")
            or path.startswith("etc/uci-defaults/")
            or path
            in (
                "postinst",
                "prerm",
                "postrm",
                "preinst",
                ".post-install",
                ".pre-install",
                ".post-upgrade",
                ".pre-upgrade",
                ".post-deinstall",
                ".pre-deinstall",
            )
            or path.endswith(".sh")
            or any(p in path for p in patterns)
        )

    def process_python_content(content):
        """Replaces __version__ in python content."""
        if not version:
            return content
        text = content
        if isinstance(content, bytes):
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return content  # Not a valid UTF-8 python file, skip

        # Regex to match __version__ = "..." or '...'
        pattern = r'(__version__\s*=\s*)(["\'])(?:(?!\2).)*\2'
        replacement = rf'\1"{version}"'
        new_text = re.sub(pattern, replacement, text)

        if isinstance(content, bytes):
            return new_text.encode("utf-8")
        return new_text

    def is_python(path, content):
        """Determines if a file is a Python file."""
        if path.endswith(".py"):
            return True
        if isinstance(content, Path) and content.suffix == ".py":
            return True

        # Check shebang
        text_head = ""
        if isinstance(content, (str, bytes)):
            text_head = content[:100]
            if isinstance(text_head, bytes):
                try:
                    text_head = text_head.decode("utf-8", errors="ignore")
                except Exception:  # pylint: disable=broad-except
                    return False
        elif isinstance(content, Path):
            try:
                with open(content, "r", encoding="utf-8", errors="ignore") as f:
                    text_head = f.read(100)
            except Exception:  # pylint: disable=broad-except
                pass

        if text_head.startswith("#!") and "python" in text_head.splitlines()[0]:
            return True

        return False

    def local_reset_tar_info(tarinfo):
        """Resets uid/gid and sets permissions based on patterns."""
        tarinfo.uid = tarinfo.gid = 0
        tarinfo.uname = tarinfo.gname = "root"
        if tarinfo.isdir() or should_be_executable(tarinfo.name):
            tarinfo.mode = 0o755
        else:
            tarinfo.mode = 0o644
        return tarinfo

    mode = "w" if strip_padding else "w:gz"
    with tarfile.open(fileobj=buffer, mode=mode, format=tarfile.GNU_FORMAT) as tar:
        # Sort files to ensure stable archive
        for path in sorted(files.keys()):
            content = files[path]
            # Ensure parent directories are present
            parts = path.split("/")
            for i in range(1, len(parts)):
                parent = "/".join(parts[:i])
                if parent not in added_dirs:
                    dir_info = tarfile.TarInfo(name=parent)
                    dir_info.type = tarfile.DIRTYPE
                    dir_info.mode = 0o755
                    dir_info.mtime = arc_mtime
                    dir_info.uid = dir_info.gid = 0
                    dir_info.uname = dir_info.gname = "root"
                    tar.addfile(dir_info)
                    added_dirs.add(parent)

            if isinstance(content, (str, bytes)) and not isinstance(content, Path):
                if is_python(path, content):
                    content = process_python_content(content)
                if isinstance(content, str):
                    content = to_unix(content).encode("utf-8")
                elif isinstance(content, bytes):
                    content = to_unix(content)
                info = tarfile.TarInfo(name=path)
                info.size = len(content)
                info.mtime = arc_mtime
                info.mode = 0o755 if should_be_executable(path) else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                tar.addfile(info, io.BytesIO(content))
            else:
                # content is a local path
                converted = to_unix(content)
                if isinstance(converted, str):
                    if is_python(path, content):
                        converted = process_python_content(converted)
                    data = converted.encode("utf-8")
                    info = tarfile.TarInfo(name=path)
                    info.size = len(data)
                    info.mtime = arc_mtime
                    info.mode = 0o755 if should_be_executable(path) else 0o644
                    info.uid = info.gid = 0
                    info.uname = info.gname = "root"
                    tar.addfile(info, io.BytesIO(data))
                else:
                    tar.add(str(content), arcname=path, filter=local_reset_tar_info)
    tar_bytes = buffer.getvalue()
    if strip_padding:
        if tar_bytes.endswith(b"\x00" * 1024):
            tar_bytes = tar_bytes[:-1024]
        return gzip.compress(tar_bytes)
    return tar_bytes


def create_ar_archive(filename, files, mtime=None):
    """Creates a Debian-compatible 'ar' archive."""
    arc_mtime = mtime or int(time.time())
    with open(filename, "wb") as f:
        f.write(b"!<arch>\n")
        for name, content in files:
            # ar header: 60 bytes
            header = f"{name:<16}{arc_mtime:<12}{0:<6}{0:<6}{0o100644:<8o}{len(content):<10}\x60\n"
            f.write(header.encode("ascii"))
            f.write(content)
            if len(content) % 2 != 0:
                f.write(b"\n")


def _get_max_mtime(base_dir, status_output, commit_ts):
    """Finds the latest mtime among changed/untracked files."""
    max_mtime = commit_ts
    for line in status_output.splitlines():
        if len(line) < 4:
            continue
        # Line format: "XY path" or "XY path -> newpath"
        path_part = line[3:].split(" -> ")[-1].strip('"')
        full_path = base_dir / path_part
        if full_path.exists():
            try:
                max_mtime = max(max_mtime, os.path.getmtime(full_path))
            except OSError:
                pass
    return int(max_mtime)


def get_project_version(pyproject_path):
    """Determines the project version and stable timestamp."""
    base_dir = Path(pyproject_path).parent

    def get_git_output(args):
        try:
            return subprocess.check_output(
                args, cwd=base_dir, stderr=subprocess.DEVNULL, text=True
            ).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

    # Get last commit timestamp as baseline
    ts_str = get_git_output(["git", "log", "-1", "--format=%ct"])
    commit_ts = int(ts_str) if ts_str else int(time.time())

    # Check for changes
    status_output = get_git_output(["git", "status", "--porcelain"])
    timestamp_int = (
        _get_max_mtime(base_dir, status_output, commit_ts)
        if status_output
        else commit_ts
    )

    timestamp_str = datetime.datetime.fromtimestamp(
        timestamp_int, tz=datetime.timezone.utc
    ).strftime("%Y%m%d.%H%M%S")

    # Try finding version in pyproject.toml or Cargo.toml
    base_version = "0.1.0"
    if pyproject_path and pyproject_path.exists():
        try:
            with open(pyproject_path, "rb") as f:
                data = tomllib.load(f)
                if pyproject_path.name == "Cargo.toml":
                    base_version = data.get("package", {}).get("version", base_version)
                else:
                    base_version = data.get("project", {}).get("version", base_version)
        except (ImportError, KeyError, ValueError):
            pass

    # Try finding exact tag on HEAD
    exact_tag = get_git_output(["git", "describe", "--tags", "--exact-match"])
    if exact_tag and not status_output:
        version = exact_tag
    else:
        version = f"{base_version}+{timestamp_str}"

    if version.startswith("v"):
        version = version[1:]

    return version, timestamp_int


def get_deterministic_schedule(name, sched_type="hourly"):
    """Calculates a deterministic cron schedule for a given name and type.

    Types:
    - hourly: picks a fixed minute.
    - daily: picks fixed minute and hour (80% chance for 23:00-05:00).
    - weekly: picks fixed minute, hour (80% chance for night), and day of week.
    """

    def get_hash(salt):
        return int(hashlib.md5((name + salt).encode()).hexdigest(), 16)

    sched_min = get_hash("") % 60

    if sched_type == "hourly":
        return {"min": str(sched_min)}

    # Hour selection with 80% night preference (23, 0, 1, 2, 3, 4)
    night_hours = [23] + list(range(5))
    h_seed = get_hash("hour") % 100
    if h_seed < 80:
        hour = night_hours[get_hash("night") % len(night_hours)]
    else:
        day_hours = [h for h in range(24) if h not in night_hours]
        hour = day_hours[get_hash("day") % len(day_hours)]

    if sched_type == "daily":
        return {"min": str(sched_min), "hour": str(hour)}

    if sched_type == "weekly":
        dow = get_hash("dow") % 7
        return {"min": str(sched_min), "hour": str(hour), "dow": str(dow)}

    return {"min": str(sched_min)}
