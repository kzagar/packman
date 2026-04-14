"""Tests for the packman deployer."""

from unittest.mock import patch, MagicMock
import pytest
from packman.deployer import Deployer

# pylint: disable=redefined-outer-name,protected-access


@pytest.fixture
def mock_config(tmp_path):
    """Fixture to provide a mock packman.toml configuration."""
    config = tmp_path / "packman.toml"
    config.write_text(
        """
[hosts.test-host]
addr = "1.2.3.4"
user = "testuser"
type = "ipk"

[package.test-pkg]
hosts = ["test-host"]
script = "echo success"
""",
        encoding="utf-8",
    )
    return config


def test_deployer_init(mock_config):
    """Test deployer initialization."""
    deployer = Deployer(mock_config)
    assert "test-host" in deployer.hosts
    assert "test-pkg" in deployer.packages_cfg


@patch("subprocess.run")
def test_deployer_run_cmd_windows(mock_run, mock_config):
    """Test running a command on a host (Windows)."""
    deployer = Deployer(mock_config)
    with patch("os.name", "nt"):
        mock_run.return_value = MagicMock(returncode=0, stdout="out", stderr="")

        code, _, _ = deployer._run_cmd("test-cmd", "test-host")

        assert code == 0
        # On Windows, should use plink
        assert "plink" in mock_run.call_args[0][0]
        assert "test-cmd" in mock_run.call_args[0][0]


@patch("subprocess.run")
def test_deployer_run_cmd_linux(mock_run, mock_config):
    """Test running a command on a host (Linux)."""
    deployer = Deployer(mock_config)
    with patch("os.name", "posix"):
        mock_run.return_value = MagicMock(returncode=0, stdout="out", stderr="")

        code, _, _ = deployer._run_cmd("test-cmd", "test-host")

        assert code == 0
        # On Linux, should use ssh
        assert "ssh" in mock_run.call_args[0][0]
        assert "test-cmd" in mock_run.call_args[0][0]


@patch("subprocess.run")
def test_deployer_transfer_file_windows_ipk(mock_run, mock_config):
    """Test transferring an IPK file (Windows)."""
    deployer = Deployer(mock_config)
    with patch("os.name", "nt"):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        code, _, _ = deployer._transfer_file(
            "local.ipk", "/tmp/remote.ipk", "test-host"
        )

        assert code == 0
        # On Windows for IPK, should use pscp and add -scp
        assert "pscp" in mock_run.call_args[0][0]
        assert "-scp" in mock_run.call_args[0][0]


@patch("subprocess.run")
def test_deploy(mock_run, mock_config):
    """Test full deployment flow."""
    deployer = Deployer(mock_config)
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    deployer.deploy({"test-pkg": ("pkg.ipk", "ipk")}, reinstall=True)

    # Verify transfer, install, script, cleanup
    assert mock_run.call_count == 4
    # Check that force-reinstall was used
    found_force = False
    for call in mock_run.call_args_list:
        cmd_list = call[0][0]
        if any("--force-reinstall" in part for part in cmd_list):
            found_force = True
            break
    assert found_force
