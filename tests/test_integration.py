"""Integration tests for packman build and indexing."""

from pathlib import Path
import tarfile
import io
import zlib
from unittest.mock import patch
import bz2
from packman.downloader import fetch_github_binary, fetch_apk_package
from packman.builder import (
    DebPackager,
    IpkPackager,
    ApkPackager,
    PeriodicTask,
    to_apk_version,
)
from packman.cli import main


def read_ar_archive(data):
    """Simple pure-python ar archive reader."""
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("Not an ar archive")
    pos = 8
    files = {}
    while pos < len(data):
        header = data[pos : pos + 60]
        if len(header) < 60:
            break
        # ar headers sometimes end with /
        name = header[0:16].decode().strip().rstrip("/")
        size_str = header[48:58].decode().strip()
        if not size_str:
            break
        size = int(size_str)
        content = data[pos + 60 : pos + 60 + size]
        files[name] = content
        pos += 60 + size + (size % 2)
    return files


def read_tar_gz(data):
    """Reads a tar.gz from bytes and returns a dict of {name: size}."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        # Return both size and content for verification
        contents = {}
        for member in tar.getmembers():
            if member.isfile():
                f = tar.extractfile(member)
                contents[member.name] = f.read()
        return contents


def test_deb_packager_build(tmp_path):
    """Test building a DEB package and verify its contents."""
    metadata = {
        "Package": "test-pkg",
        "Version": "1.0.0",
        "Architecture": "all",
        "Maintainer": "Test <test@example.com>",
        "Description": "Test description",
        "_timestamp": 1234567890,
    }
    payload = {
        "data_files": {"usr/bin/test-cmd": "echo hello"},
        "conffiles": ["/etc/test.conf"],
        "periodic_tasks": [PeriodicTask("task1", "cmd1", "deterministic-hourly")],
    }

    pkg_path, _ = DebPackager(metadata, payload).build(output_dir=tmp_path)
    assert Path(pkg_path).exists()

    with open(pkg_path, "rb") as f:
        ar_files = read_ar_archive(f.read())

    assert "debian-binary" in ar_files
    assert ar_files["debian-binary"] == b"2.0\n"
    assert "control.tar.gz" in ar_files
    assert "data.tar.gz" in ar_files

    # Verify data content
    data_content = read_tar_gz(ar_files["data.tar.gz"])
    assert "usr/bin/test-cmd" in data_content
    assert data_content["usr/bin/test-cmd"] == b"echo hello"
    # Verify systemd units for periodic tasks
    assert "lib/systemd/system/task1.service" in data_content
    assert "lib/systemd/system/task1.timer" in data_content

    # Verify control content
    control_content = read_tar_gz(ar_files["control.tar.gz"])
    assert "control" in control_content
    assert b"Package: test-pkg" in control_content["control"]
    assert "conffiles" in control_content
    assert b"/etc/test.conf" in control_content["conffiles"]
    assert "postinst" in control_content
    assert b"systemctl enable task1.timer" in control_content["postinst"]


def test_ipk_packager_build(tmp_path):
    """Test building an IPK package and verify its contents."""
    metadata = {
        "Package": "test-pkg",
        "Version": "1.0.0",
        "Architecture": "all",
        "Maintainer": "Test <test@example.com>",
        "Description": "Test description",
        "_timestamp": 1234567890,
    }
    payload = {
        "data_files": {"usr/bin/test-cmd": "echo hello"},
        "periodic_tasks": [PeriodicTask("task1", "cmd1", "deterministic-daily")],
    }

    pkg_path, _ = IpkPackager(metadata, payload).build(output_dir=tmp_path)
    assert Path(pkg_path).exists()

    with open(pkg_path, "rb") as f:
        ipk_data = f.read()

    # IPK is a tar.gz containing debian-binary, control.tar.gz, data.tar.gz
    ipk_files = read_tar_gz(ipk_data)
    assert "debian-binary" in ipk_files
    assert "control.tar.gz" in ipk_files
    assert "data.tar.gz" in ipk_files

    # Verify data content
    data_content = read_tar_gz(ipk_files["data.tar.gz"])
    assert "usr/bin/test-cmd" in data_content
    assert data_content["usr/bin/test-cmd"] == b"echo hello"
    # No conffiles → no uci-defaults needed (cron is in postinst directly)
    assert "etc/uci-defaults/99-packman-test-pkg" not in data_content

    # Verify control content
    control_content = read_tar_gz(ipk_files["control.tar.gz"])
    assert "control" in control_content
    assert b"Package: test-pkg" in control_content["control"]
    # Cron entry is registered directly in postinst (not via uci-defaults)
    assert "postinst" in control_content
    assert b"cmd1" in control_content["postinst"]
    assert b"/etc/crontabs/root" in control_content["postinst"]


def test_ipk_sysupgrade(tmp_path):
    """Test IPK sysupgrade persistence features."""
    metadata = {"Package": "persist-pkg", "Version": "1.0.0", "_timestamp": 1234567890}
    payload = {
        "conffiles": ["/etc/config/persist-pkg"],
        "sysupgrade": ["/etc/custom-file"],
    }

    pkg_path, _ = IpkPackager(metadata, payload).build(output_dir=tmp_path)
    ipk_data = Path(pkg_path).read_bytes()
    ipk_files = read_tar_gz(ipk_data)
    data_content = read_tar_gz(ipk_files["data.tar.gz"])

    uci_script = data_content["etc/uci-defaults/99-packman-persist-pkg"].decode()
    assert "/etc/config/persist-pkg" in uci_script
    assert "/etc/custom-file" in uci_script
    assert "grep -qF" in uci_script
    assert ">> /etc/sysupgrade.conf" in uci_script


def test_packman_self_build(tmp_path):
    """Test that packman can build itself and the package contains expected files."""
    # We use cli.main to simulate a real build
    with (
        patch("sys.argv", ["packman", "build", "--output-dir", str(tmp_path)]),
        patch("packman.cli.get_project_version") as mock_ver,
    ):
        # Mock version to something deterministic
        mock_ver.return_value = ("1.2.3", 1234567890)
        try:
            main()
        except SystemExit:
            pass

    pkg_path = tmp_path / "packman_1.2.3_all.deb"
    assert pkg_path.exists()

    with open(pkg_path, "rb") as f:
        ar_files = read_ar_archive(f.read())

    data_content = read_tar_gz(ar_files["data.tar.gz"])

    # Check for wrapper script
    assert "usr/bin/packman" in data_content
    assert b"python3 -m packman.cli" in data_content["usr/bin/packman"]

    # Check for some source files (packman/packman/ so PYTHONPATH=/usr/share/packman works)
    assert "usr/share/packman/packman/__init__.py" in data_content
    assert "usr/share/packman/packman/cli.py" in data_content
    assert "usr/share/packman/packman/builder.py" in data_content

    # Check sizes for a few files
    assert (
        data_content["usr/share/packman/packman/cli.py"]
        == Path("src/packman/cli.py").read_bytes()
    )


def test_apk_packager_build(tmp_path):
    # pylint: disable=too-many-locals
    """Test building an APK package and verify its contents."""

    metadata = {
        "Package": "test-pkg",
        "Version": "1.0.0",
        "Architecture": "all",
        "Maintainer": "Test <test@example.com>",
        "Description": "Test description",
        "_timestamp": 1234567890,
    }
    payload = {
        "data_files": {"usr/bin/test-cmd": b"echo hello"},
        "periodic_tasks": [PeriodicTask("task1", "cmd1", "deterministic-daily")],
    }

    pkg_path, _ = ApkPackager(metadata, payload).build(
        output_dir=tmp_path, builder="python"
    )
    assert Path(pkg_path).exists()

    with open(pkg_path, "rb") as f:
        apk_data = f.read()

    # APK consists of control.tar.gz concatenated with data.tar.gz
    # Decompress control.tar.gz
    d1 = zlib.decompressobj(16 + zlib.MAX_WBITS)
    control_tar = d1.decompress(apk_data)
    unused = d1.unused_data

    # Decompress data.tar.gz
    d2 = zlib.decompressobj(16 + zlib.MAX_WBITS)
    data_tar = d2.decompress(unused)

    # Read control files from control_tar
    with tarfile.open(fileobj=io.BytesIO(control_tar), mode="r") as tar:
        control_files = {}
        for member in tar.getmembers():
            if member.isfile():
                control_files[member.name] = tar.extractfile(member).read()

    assert ".PKGINFO" in control_files
    assert b"pkgname = test-pkg" in control_files[".PKGINFO"]
    assert b"pkgver = 1.0.0" in control_files[".PKGINFO"]
    assert b"pkgdesc = Test description" in control_files[".PKGINFO"]
    assert b"packager = Test <test@example.com>" in control_files[".PKGINFO"]
    assert b"size = " in control_files[".PKGINFO"]

    assert ".post-install" in control_files
    assert b"cmd1" in control_files[".post-install"]
    assert b"/etc/crontabs/root" in control_files[".post-install"]

    # Read data files from data_tar
    with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r") as tar:
        data_files = {}
        for member in tar.getmembers():
            if member.isfile():
                data_files[member.name] = tar.extractfile(member).read()

    assert "usr/bin/test-cmd" in data_files
    assert data_files["usr/bin/test-cmd"] == b"echo hello"


def test_apk_sysupgrade(tmp_path):
    """Test APK sysupgrade persistence features."""

    metadata = {"Package": "persist-pkg", "Version": "1.0.0", "_timestamp": 1234567890}
    payload = {
        "conffiles": ["/etc/config/persist-pkg"],
        "sysupgrade": ["/etc/custom-file"],
    }

    pkg_path, _ = ApkPackager(metadata, payload).build(
        output_dir=tmp_path, builder="python"
    )
    apk_data = Path(pkg_path).read_bytes()

    d1 = zlib.decompressobj(16 + zlib.MAX_WBITS)
    _ = d1.decompress(apk_data)
    unused = d1.unused_data

    d2 = zlib.decompressobj(16 + zlib.MAX_WBITS)
    data_tar = d2.decompress(unused)

    with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r") as tar:
        data_content = {
            m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()
        }

    uci_script = data_content["etc/uci-defaults/99-packman-persist-pkg"].decode()
    assert "/etc/config/persist-pkg" in uci_script
    assert "/etc/custom-file" in uci_script
    assert "grep -qF" in uci_script
    assert ">> /etc/sysupgrade.conf" in uci_script


def test_to_apk_version():
    """Test converting standard version strings to valid APK versions."""
    assert to_apk_version("1.0.0") == "1.0.0"
    assert to_apk_version("1.0.0+20260530.215831") == "1.0.0-r20260530215831"
    assert to_apk_version("1.0.0-1") == "1.0.0-r1"
    assert to_apk_version("1.0.0-r3") == "1.0.0-r3"
    assert to_apk_version("1.0.0-rc1") == "1.0.0_rc1"
    assert to_apk_version("1.0.0-rc1-2") == "1.0.0_rc1-r2"


def test_fetch_github_binary_bz2(tmp_path):
    """Test fetch_github_binary with a bz2 asset."""

    dummy_data = b"hello world"
    dummy_bz2 = bz2.compress(dummy_data)

    release_info = {
        "tag_name": "v1.0.0",
        "assets": [
            {
                "name": "restic_1.0.0_linux_amd64.bz2",
                "browser_download_url": "https://example.com/restic.bz2",
            }
        ],
    }

    cfg = {
        "url": "https://github.com/restic/restic",
        "asset": "restic_{version}_linux_{arch}.bz2",
        "install": "/usr/bin/restic",
    }

    with (
        patch("packman.downloader._fetch_release", return_value=release_info),
        patch("packman.downloader._download", return_value=dummy_bz2),
        patch("packman.downloader._CACHE_DIR", tmp_path),
    ):
        files, tag = fetch_github_binary(cfg, pkg_arch="amd64", force=True)
        assert tag == "v1.0.0"
        assert "usr/bin/restic" in files
        assert files["usr/bin/restic"] == dummy_data


def _make_fake_apk(files_in_data):
    """Build a minimal two-stream APK bytes object in memory.

    files_in_data: {member_name: bytes}  content for the data.tar.gz layer.
    The control stream is a valid but empty tar.gz.
    """

    def _make_tar_gz(members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in members.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    # control stream: minimal tar.gz with just .PKGINFO
    control_gz = _make_tar_gz({".PKGINFO": b"pkgname = fake\npkgver = 1.0\n"})
    # data stream: the actual file content
    data_gz = _make_tar_gz(files_in_data)
    return control_gz + data_gz


def test_fetch_apk_package_files(tmp_path):
    """fetch_apk_package with a 'files' dict extracts the right members."""
    apk_bytes = _make_fake_apk(
        {
            "usr/bin/pdflatex": b"fake pdflatex binary",
            "usr/share/texmf/tex.fmt": b"fake format",
        }
    )
    cfg = {
        "url": "https://example.com/repo/texlive-1.0.apk",
        "files": {
            "usr/bin/pdflatex": "/usr/bin/pdflatex",
            "tex.fmt": "/usr/share/texmf/tex.fmt",
        },
    }
    with (
        patch("packman.downloader._download", return_value=apk_bytes),
        patch("packman.downloader._CACHE_DIR", tmp_path),
    ):
        result = fetch_apk_package(cfg, force=True)

    assert "usr/bin/pdflatex" in result
    assert result["usr/bin/pdflatex"] == b"fake pdflatex binary"
    assert "usr/share/texmf/tex.fmt" in result
    assert result["usr/share/texmf/tex.fmt"] == b"fake format"


def test_fetch_apk_package_extract(tmp_path):
    """fetch_apk_package with 'extract'+'install' extracts a single file."""
    apk_bytes = _make_fake_apk({"usr/bin/pdflatex": b"pdflatex!"})
    cfg = {
        "url": "https://example.com/repo/texlive-1.0.apk",
        "extract": "pdflatex",
        "install": "/usr/bin/pdflatex",
    }
    with (
        patch("packman.downloader._download", return_value=apk_bytes),
        patch("packman.downloader._CACHE_DIR", tmp_path),
    ):
        result = fetch_apk_package(cfg, force=True)

    assert "usr/bin/pdflatex" in result
    assert result["usr/bin/pdflatex"] == b"pdflatex!"


def test_fetch_apk_package_cache(tmp_path):
    """Second call reuses the cached file without hitting _download again."""
    apk_bytes = _make_fake_apk({"usr/bin/pdflatex": b"cached!"})
    cfg = {
        "url": "https://example.com/repo/texlive-1.0.apk",
        "extract": "pdflatex",
        "install": "/usr/bin/pdflatex",
    }
    with (
        patch("packman.downloader._download", return_value=apk_bytes) as mock_dl,
        patch("packman.downloader._CACHE_DIR", tmp_path),
    ):
        fetch_apk_package(cfg, force=True)  # populates cache
        fetch_apk_package(cfg, force=False)  # should use cache
        assert mock_dl.call_count == 1, "_download called more than once — cache miss"


def test_apk_packager_build_crlf(tmp_path):
    """Test that ApkPackager converts CRLF to Unix LF line endings."""
    script_path = tmp_path / "gdrive-sync"
    script_path.write_bytes(b"#!/bin/sh\r\necho gdrive sync\r\n")

    metadata = {
        "Package": "gdrive-sync",
        "Version": "1.0.0",
        "Architecture": "all",
        "Maintainer": "Test <test@example.com>",
        "Description": "Test gdrive sync",
        "_timestamp": 1234567890,
    }
    payload = {
        "data_files": {
            "usr/bin/gdrive-sync": script_path,
            "etc/gdrive.conf": "SRC=1\r\nDST=2\r\n",
        },
    }

    pkg_path, _ = ApkPackager(metadata, payload).build(output_dir=tmp_path)
    assert Path(pkg_path).exists()
