"""Tests for packman CLI."""

from unittest import mock
from packman.cli import (
    main,
    _detect_rust_triple,
    _run_rust_build,
)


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


# ── Rust build helpers ─────────────────────────────────────────────────────


def test_detect_rust_triple_from_src_path():
    """Triple is extracted from target/<triple>/release/<bin> src path."""
    pkg_cfg = {
        "files": [
            {
                "src": "target/aarch64-unknown-linux-musl/release/rws",
                "dst": "/usr/bin/rws",
            },
        ]
    }
    assert (
        _detect_rust_triple(pkg_cfg, "aarch64_cortex-a53")
        == "aarch64-unknown-linux-musl"
    )


def test_detect_rust_triple_from_src_path_dict():
    """Triple extraction works when files is a dict (src → dst)."""
    pkg_cfg = {
        "files": {
            "target/x86_64-unknown-linux-musl/release/rws": "/usr/bin/rws",
        }
    }
    assert _detect_rust_triple(pkg_cfg, "amd64") == "x86_64-unknown-linux-musl"


def test_detect_rust_triple_fallback_to_arch_map(tmp_path):
    """Falls back to _ARCH_TO_RUST_TRIPLE when no cargo path in files but Cargo.toml exists."""
    (tmp_path / "Cargo.toml").write_text("[package]")
    pkg_cfg = {"files": [{"src": "scripts/rws.init", "dst": "/etc/init.d/rws"}]}
    assert (
        _detect_rust_triple(pkg_cfg, "amd64", tmp_path) == "x86_64-unknown-linux-musl"
    )
    assert (
        _detect_rust_triple(pkg_cfg, "aarch64_cortex-a53", tmp_path)
        == "aarch64-unknown-linux-musl"
    )


def test_detect_rust_triple_no_base_dir_returns_none():
    """Returns None when base_dir is not given (no Cargo.toml check possible)."""
    pkg_cfg = {"files": [{"src": "scripts/rws.init", "dst": "/etc/init.d/rws"}]}
    assert _detect_rust_triple(pkg_cfg, "amd64") is None


def test_detect_rust_triple_unknown_arch():
    """Returns None when no triple can be determined."""
    pkg_cfg = {"files": [{"src": "scripts/wrapper.sh", "dst": "/usr/bin/app"}]}
    assert _detect_rust_triple(pkg_cfg, "noarch") is None


def test_run_rust_build_uses_zigbuild_when_available(tmp_path):
    """Uses 'cargo zigbuild' when 'cargo-zigbuild' is on PATH."""
    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text(
        '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n'
    )

    with mock.patch(
        "shutil.which",
        side_effect=lambda name: (
            "/usr/bin/cargo-zigbuild" if name == "cargo-zigbuild" else None
        ),
    ):
        with mock.patch(
            "subprocess.run", return_value=mock.Mock(returncode=0)
        ) as mock_run:
            _run_rust_build("aarch64-unknown-linux-musl", tmp_path)
            cmd = mock_run.call_args[0][0]
            assert cmd[:2] == ["cargo", "zigbuild"]
            assert "--target" in cmd
            assert "aarch64-unknown-linux-musl" in cmd


def test_run_rust_build_uses_cross_when_available(tmp_path):
    """Uses 'cross' when it is on PATH and 'cargo-zigbuild' is absent."""
    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text(
        '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n'
    )

    with mock.patch(
        "shutil.which",
        side_effect=lambda name: "/usr/bin/cross" if name == "cross" else None,
    ):
        with mock.patch(
            "subprocess.run", return_value=mock.Mock(returncode=0)
        ) as mock_run:
            _run_rust_build("aarch64-unknown-linux-musl", tmp_path)
            cmd = mock_run.call_args[0][0]
            assert cmd[0] == "cross"
            assert "--target" in cmd
            assert "aarch64-unknown-linux-musl" in cmd


def test_run_rust_build_falls_back_to_cargo(tmp_path):
    """Falls back to 'cargo' when 'cross' is not installed."""
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n'
    )

    with mock.patch("shutil.which", return_value=None):
        with mock.patch(
            "subprocess.run", return_value=mock.Mock(returncode=0)
        ) as mock_run:
            _run_rust_build("x86_64-unknown-linux-musl", tmp_path)
            cmd = mock_run.call_args[0][0]
            assert cmd[0] == "cargo"


def test_run_rust_build_raises_on_failure(tmp_path):
    """Raises RuntimeError when the build command exits non-zero."""
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n'
    )

    with mock.patch("shutil.which", return_value=None):
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1)):
            try:
                _run_rust_build("x86_64-unknown-linux-musl", tmp_path)
                assert False, "Expected RuntimeError"
            except RuntimeError as exc:
                assert "Rust build failed" in str(exc)


def test_run_rust_build_missing_cargo_toml(tmp_path):
    """Raises RuntimeError when Cargo.toml does not exist."""
    try:
        _run_rust_build("x86_64-unknown-linux-musl", tmp_path)
        assert False, "Expected RuntimeError"
    except RuntimeError as exc:
        assert "Cargo.toml not found" in str(exc)


def test_no_rust_build_flag_skips_compilation(tmp_path):
    """--no-rust-build prevents _run_rust_build from being called."""
    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text(
        """
[package]
name = "myapp"
version = "0.1.0"
edition = "2021"

[[tool.packman.package]]
name = "myapp"
types = ["deb"]
architectures = ["amd64"]

[[tool.packman.package.files]]
src = "target/x86_64-unknown-linux-musl/release/myapp"
dst = "/usr/bin/myapp"
""",
        encoding="utf-8",
    )

    # Create a fake binary so packman doesn't fail on missing file
    target_dir = tmp_path / "target" / "x86_64-unknown-linux-musl" / "release"
    target_dir.mkdir(parents=True)
    (target_dir / "myapp").write_bytes(b"\x7fELF fake binary")

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch(
            "sys.argv",
            ["packman", "build", "--no-rust-build", "--output-dir", str(tmp_path)],
        ):
            with mock.patch("subprocess.check_output", side_effect=FileNotFoundError):
                with mock.patch("packman.cli._run_rust_build") as mock_build:
                    main()
                    mock_build.assert_not_called()


def test_arm_and_armhf_deb_architectures(tmp_path):
    """Builds distinct _arm.deb (Termux) and _armhf.deb (Debian) packages."""
    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text(
        """
[package]
name = "myapp"
version = "0.1.0"
edition = "2021"

[[tool.packman.package]]
name = "myapp"
types = ["deb"]
architectures = ["arm", "armhf"]

[[tool.packman.package.files]]
src = "target/armv7-unknown-linux-musleabihf/release/myapp"
dst = "/usr/bin/myapp"
""",
        encoding="utf-8",
    )

    target_dir = tmp_path / "target" / "armv7-unknown-linux-musleabihf" / "release"
    target_dir.mkdir(parents=True)
    (target_dir / "myapp").write_bytes(b"\x7fELF fake armv7 binary")

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        with mock.patch(
            "sys.argv",
            ["packman", "build", "--no-rust-build", "--output-dir", str(tmp_path)],
        ):
            with mock.patch("subprocess.check_output", side_effect=FileNotFoundError):
                main()

    built_names = {p.name for p in tmp_path.glob("*.deb")}
    assert any(name.endswith("_arm.deb") for name in built_names)
    assert any(name.endswith("_armhf.deb") for name in built_names)
    assert not any(name.endswith("_all.deb") for name in built_names)
