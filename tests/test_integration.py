"""Integration tests for packman build and indexing."""

from pathlib import Path
import tarfile
import io
from unittest.mock import patch
from packman.builder import DebPackager, IpkPackager, PeriodicTask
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
    assert "etc/uci-defaults/99-packman-test-pkg" in data_content
    uci_script = data_content["etc/uci-defaults/99-packman-test-pkg"].decode()
    assert "cmd1" in uci_script
    assert "rm -f /etc/uci-defaults/99-packman-test-pkg" in uci_script

    # Verify control content
    control_content = read_tar_gz(ipk_files["control.tar.gz"])
    assert "control" in control_content
    assert b"Package: test-pkg" in control_content["control"]
    # IPK periodic tasks are now in uci-defaults, postinst should call it
    assert "postinst" in control_content
    assert b"sh /etc/uci-defaults/99-packman-test-pkg" in control_content["postinst"]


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

    # Check for some source files
    assert "usr/share/packman/__init__.py" in data_content
    assert "usr/share/packman/cli.py" in data_content
    assert "usr/share/packman/builder.py" in data_content

    # Check sizes for a few files
    assert (
        data_content["usr/share/packman/cli.py"]
        == Path("src/packman/cli.py").read_bytes()
    )
