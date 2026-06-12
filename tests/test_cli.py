"""Tests for packman CLI."""

from unittest import mock
from packman.cli import main


def test_cli_build_no_config(tmp_path, capsys):
    """Test CLI build when no config is found."""
    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch("sys.argv", ["packman", "build"]):
            # sys.exit(1) will be called, but since we're mocking it,
            # the code continues with None. We just check the print.
            with mock.patch("sys.exit") as mock_exit:
                try:
                    main()
                except TypeError:
                    # This happens in the test because sys.exit doesn't stop execution
                    pass

                captured = capsys.readouterr()
                assert "pyproject.toml or Cargo.toml not found" in captured.out
                mock_exit.assert_called_once_with(1)


def test_cli_build_success(tmp_path, capsys):
    """Test CLI build with a dummy config."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.packman]
maintainer = "Test <test@example.com>"
types = ["deb"]

[[tool.packman.package]]
name = "test-pkg"
description = "Test"

[tool.packman.package.files]
"hello.txt" = "/usr/bin/hello"
""",
        encoding="utf-8",
    )

    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch(
            "sys.argv", ["packman", "build", "--output-dir", str(tmp_path)]
        ):
            with mock.patch("subprocess.check_output", side_effect=FileNotFoundError):
                main()

    captured = capsys.readouterr()
    assert "Building" in captured.out
    assert "test-pkg (DEB)" in captured.out

    # Check if any .deb exists
    debs = list(tmp_path.glob("test-pkg_*.deb"))
    assert len(debs) == 1


def test_cli_build_default_output_dir(tmp_path, monkeypatch):
    """Test CLI build defaults to 'build' subfolder."""
    monkeypatch.chdir(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.packman]
maintainer = "Test <test@example.com>"
types = ["deb"]

[[tool.packman.package]]
name = "test-pkg-default"
description = "Test"

[tool.packman.package.files]
"hello.txt" = "/usr/bin/hello"
""",
        encoding="utf-8",
    )

    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch("sys.argv", ["packman", "build"]):
            with mock.patch("subprocess.check_output", side_effect=FileNotFoundError):
                main()

    # The package should be created in the "build" subfolder inside tmp_path
    build_dir = tmp_path / "build"
    assert build_dir.exists()
    debs = list(build_dir.glob("test-pkg-default_*.deb"))
    assert len(debs) == 1


def test_cli_build_short_flag(tmp_path, monkeypatch):
    """Test CLI build with short flag '-o'."""
    monkeypatch.chdir(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.packman]
maintainer = "Test <test@example.com>"
types = ["deb"]

[[tool.packman.package]]
name = "test-pkg-short"
description = "Test"

[tool.packman.package.files]
"hello.txt" = "/usr/bin/hello"
""",
        encoding="utf-8",
    )

    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    custom_dir = tmp_path / "my-custom-output"

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch("sys.argv", ["packman", "build", "-o", str(custom_dir)]):
            with mock.patch("subprocess.check_output", side_effect=FileNotFoundError):
                main()

    assert custom_dir.exists()
    debs = list(custom_dir.glob("test-pkg-short_*.deb"))
    assert len(debs) == 1


def test_download_and_extract_pip_deps_with_custom_index():
    # pylint: disable=import-outside-toplevel,broad-exception-caught
    """Test that custom pip index options are passed to pip download command."""
    from packman.cli import _download_and_extract_pip_deps

    pkg_cfg = {
        "name": "test-pkg",
        "pip_install": ["requests"],
        "pip_index_url": "https://my-index.com/simple",
        "pip_extra_index_url": ["https://extra-index.com/simple"],
    }
    context = {
        "globals_cfg": {},
        "built_packages": {},
    }

    with mock.patch("subprocess.check_call") as mock_check_call:
        with mock.patch("zipfile.ZipFile"):
            try:
                _download_and_extract_pip_deps(pkg_cfg, "deb", "x86_64", context)
            except Exception:
                pass

            assert mock_check_call.called
            args = mock_check_call.call_args[0][0]
            assert "--index-url" in args
            assert "https://my-index.com/simple" in args
            assert "--extra-index-url" in args
            assert "https://extra-index.com/simple" in args
