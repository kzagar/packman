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
                assert "pyproject.toml not found" in captured.out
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
