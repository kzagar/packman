"""CLI interface for packman."""

import argparse
import os
import shutil
import re
import sys
import subprocess
import tempfile
import zipfile
from pathlib import Path

import tomllib

from . import __version__ as packman_version
from .builder import DebPackager, IpkPackager, ApkPackager, SpkPackager, PeriodicTask
from .deployer import Deployer
from .downloader import (
    fetch_apk_package,
    fetch_github_binary,
    fetch_release_tag,
    fetch_source_build,
)
from .utils import get_project_version, to_unix

# Mapping from packman/OpenWrt architecture names to Rust target triples.
# Used by the automatic Rust build step when a package file src path does NOT
# already encode the triple (e.g. a plain ``target/release/bin`` path).
_ARCH_TO_RUST_TRIPLE = {
    # x86-64
    "x86_64": "x86_64-unknown-linux-musl",
    "amd64": "x86_64-unknown-linux-musl",
    # AArch64 (OpenWrt vendor-qualified and generic)
    "aarch64": "aarch64-unknown-linux-musl",
    "arm64": "aarch64-unknown-linux-musl",
    "aarch64_cortex-a53": "aarch64-unknown-linux-musl",
    "aarch64_cortex-a72": "aarch64-unknown-linux-musl",
    "aarch64_generic": "aarch64-unknown-linux-musl",
    # ARMv7 / Termux 32-bit ARM
    "arm": "armv7-unknown-linux-musleabihf",
    "armhf": "armv7-unknown-linux-musleabihf",
    "armv7": "armv7-unknown-linux-musleabihf",
    "armv7l": "armv7-unknown-linux-musleabihf",
}


def find_project_file():
    """Finds pyproject.toml or Cargo.toml in current or parent directories."""
    curr = Path.cwd()
    while curr != curr.parent:
        for filename in ["pyproject.toml", "Cargo.toml"]:
            p = curr / filename
            if p.exists():
                return p
        curr = curr.parent
    return None


def _parse_files_item(base_dir, dst, content_dict, data_files):
    """Inner loop for parsing files."""
    dst = dst.lstrip("/")
    if "content" in content_dict:
        data_files[dst] = to_unix(content_dict["content"])
    elif "src" in content_dict:
        src_path = base_dir / content_dict["src"]
        if src_path.is_dir():
            for p in src_path.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(src_path)
                    full_dst = (Path(dst) / rel).as_posix()
                    data_files[full_dst] = to_unix(p)
        else:
            data_files[dst] = to_unix(src_path)


def _parse_files(base_dir, files_cfg):
    """Parses files configuration (dict or list of dicts)."""
    data_files = {}
    if isinstance(files_cfg, dict):
        for src, dst in files_cfg.items():
            _parse_files_item(base_dir, dst, {"src": src}, data_files)
    elif isinstance(files_cfg, list):
        for f_cfg in files_cfg:
            _parse_files_item(base_dir, f_cfg.get("dst"), f_cfg, data_files)
    return data_files


def _payload_has_native_binary(data_files):
    """Returns True if any payload file is a native ELF binary.

    Used to pick the package architecture per OpenWrt convention: a package is
    arch-specific only if it ships compiled binaries (an executable or shared
    object); otherwise it is noarch regardless of the configured target arch.
    Binary payload entries are stored as Path objects (see ``to_unix``).
    """
    for value in data_files.values():
        if isinstance(value, Path):
            try:
                with open(value, "rb") as fh:
                    if fh.read(4) == b"\x7fELF":
                        return True
            except OSError:
                continue
        elif isinstance(value, bytes):
            if value.startswith(b"\x7fELF"):
                return True
    return False


def _add_wrappers(data_files, pkg_cfg, version=None):
    """Generates and adds wrapper scripts to data_files."""
    wrappers_cfg = pkg_cfg.get("wrapper", [])
    if isinstance(wrappers_cfg, dict):
        wrappers_cfg = [wrappers_cfg]

    for w in wrappers_cfg:
        w_name = w.get("name")
        w_module = w.get("module")
        w_path = w.get("pythonpath")
        if not w_path:
            pkg_name = pkg_cfg.get("name")
            w_path = f"/usr/share/{pkg_name}"

        w_dst = w.get("dst", f"usr/bin/{w_name}").lstrip("/")
        env_key = w_name.upper().replace("-", "_") + "_VERSION"
        version_line = f"export {env_key}={version}\n" if version else ""
        content = (
            f"#!/bin/sh\n"
            f"{version_line}"
            f"export PYTHONPATH=$PYTHONPATH:{w_path}\n"
            f'exec python3 -m {w_module} "$@"\n'
        )
        data_files[w_dst] = content


def _prepare_payload(base_dir, pkg_cfg, packager_type, version=None):
    """Prepares the payload (data files and scripts) for a package."""
    # Shared files
    files_cfg = pkg_cfg.get("files", {})
    data_files = _parse_files(base_dir, files_cfg)

    # Support platform-specific files if they are in sub-keys of "files" (if dict)
    # or in separate "files_deb" / "files_ipk" keys.
    if isinstance(files_cfg, dict) and packager_type in files_cfg:
        data_files.update(_parse_files(base_dir, files_cfg[packager_type]))

    platform_files_cfg = pkg_cfg.get(f"files_{packager_type}")
    if platform_files_cfg:
        data_files.update(_parse_files(base_dir, platform_files_cfg))

    all_scripts = pkg_cfg.get("scripts", {})
    # Handle scripts.deb / scripts.ipk / scripts (flat)
    if packager_type in all_scripts:
        scripts_cfg = all_scripts[packager_type]
    else:
        # Fallback to flat scripts if they don't look like platform-specific sections
        scripts_cfg = {
            k: v
            for k, v in all_scripts.items()
            if k not in ["deb", "ipk", "opk", "apk", "spk"]
        }

    scripts = {
        name: (
            to_unix(base_dir / content)
            if isinstance(content, str) and (base_dir / content).exists()
            else content
        )
        for name, content in scripts_cfg.items()
    }

    # conffiles merge
    conffiles = pkg_cfg.get("conffiles", [])[:]
    platform_conffiles = pkg_cfg.get(f"conffiles_{packager_type}")
    if platform_conffiles:
        conffiles.extend(platform_conffiles)

    # sysupgrade merge (only for ipk/opk/apk)
    sysupgrade = []
    if packager_type in ["ipk", "opk", "apk"]:
        sysupgrade = pkg_cfg.get("sysupgrade", [])[:]
        platform_sysupgrade = pkg_cfg.get(f"sysupgrade_{packager_type}")
        if platform_sysupgrade:
            sysupgrade.extend(platform_sysupgrade)

    # Wrappers
    _add_wrappers(data_files, pkg_cfg, version=version)

    return data_files, scripts, conffiles, sysupgrade


def _resolve_source_builds(pkg_cfg, pkg_arch=None, force=False):
    """Builds binaries from source / git_source entries.

    Returns (extra_data_files, resolved_version) where resolved_version is the
    release tag (v-stripped) of the first entry, or None if no entries.
    """
    source_cfgs = pkg_cfg.get("source") or pkg_cfg.get("git_source")
    if not source_cfgs:
        return {}, None
    if isinstance(source_cfgs, dict):
        source_cfgs = [source_cfgs]

    extra_files = {}
    resolved_version = None
    for cfg in source_cfgs:
        files_dict, tag = fetch_source_build(cfg, pkg_arch=pkg_arch, force=force)
        extra_files.update(files_dict)
        if resolved_version is None:
            resolved_version = tag.lstrip("v")

    return extra_files, resolved_version


def _resolve_github_releases(pkg_cfg, pkg_arch=None, force=False):
    """Downloads binaries from github_release entries.

    Returns (extra_data_files, resolved_version) where resolved_version is the
    release tag (v-stripped) of the first entry, or None if no entries.
    """
    release_cfgs = pkg_cfg.get("github_release")
    if not release_cfgs:
        return {}, None
    if isinstance(release_cfgs, dict):
        release_cfgs = [release_cfgs]

    extra_files = {}
    resolved_version = None
    for cfg in release_cfgs:
        files_dict, tag = fetch_github_binary(cfg, pkg_arch=pkg_arch, force=force)
        extra_files.update(files_dict)
        if resolved_version is None:
            resolved_version = tag.lstrip("v")

    return extra_files, resolved_version


def _resolve_explicit_version(pkg_cfg, target_arch, version, force=False):
    """Resolves explicit package version, handling 'latest' and build suffixes."""
    explicit_version = pkg_cfg.get("version")
    if explicit_version == "latest":
        _, explicit_version = _resolve_source_builds(
            pkg_cfg, pkg_arch=target_arch, force=force
        )
        if not explicit_version:
            _, explicit_version = _resolve_github_releases(
                pkg_cfg, pkg_arch=target_arch, force=force
            )
        if not explicit_version:
            upstream_url = pkg_cfg.get("upstream_url") or pkg_cfg.get("releases_url")
            if upstream_url:
                try:
                    explicit_version = fetch_release_tag(
                        upstream_url, version_req="latest", force=force
                    )
                except Exception as e:  # pylint: disable=broad-except
                    print(
                        f"    [warning] Failed to resolve latest version "
                        f"from {upstream_url}: {e}"
                    )
    if explicit_version and "+" in version:
        explicit_version = f"{explicit_version}+{version.split('+', 1)[1]}"
    return explicit_version


def _resolve_apk_sources(pkg_cfg, force=False):
    """Downloads and extracts files from apk_source entries.

    apk_source can be a single dict or a list of dicts.  Each entry must have
    a 'url' key pointing directly to an .apk file, plus either a 'files' dict
    or 'extract'/'install' keys selecting which files to pull from the package.

    Downloads are cached under ~/.local/share/packman/downloads/apk-packages/.
    Pass --force on the CLI to bypass the cache.

    Returns a dict of extra data_files ready to merge into the payload.
    """
    source_cfgs = pkg_cfg.get("apk_source")
    if not source_cfgs:
        return {}
    if isinstance(source_cfgs, dict):
        source_cfgs = [source_cfgs]

    extra_files = {}
    for cfg in source_cfgs:
        files_dict = fetch_apk_package(cfg, force=force)
        extra_files.update(files_dict)

    return extra_files


def _get_pip_platform(target_arch, packager_type):
    """Maps target architecture and packager type to a pip platform tag."""
    norm_arch = target_arch.lower()
    if norm_arch in ["amd64", "x86_64"]:
        pip_arch = "x86_64"
    elif norm_arch in ["arm64", "aarch64"]:
        pip_arch = "aarch64"
    else:
        return None

    if packager_type in ["apk", "ipk", "opk"]:
        return f"musllinux_1_2_{pip_arch}"
    return f"manylinux_2_17_{pip_arch}"


def _download_and_extract_pip_deps(pkg_cfg, packager_type, target_arch, context):
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    """Downloads pip dependencies for target_arch/packager_type and returns extra data_files."""
    pip_install = pkg_cfg.get("pip_install")
    if pip_install is None:
        # Fall back to project-level dependencies
        pyproject_data = context.get("pyproject_data", {})
        pip_install = pyproject_data.get("project", {}).get("dependencies", [])

    if not pip_install:
        return {}

    if isinstance(pip_install, str):
        pip_install = [pip_install]

    platform = _get_pip_platform(target_arch, packager_type)
    globals_cfg = context["globals_cfg"]
    python_version = pkg_cfg.get("python_version") or globals_cfg.get(
        "python_version", "3.13"
    )

    extra_files = {}
    tmp_dir_obj = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
    context.setdefault("temp_dirs", []).append(tmp_dir_obj)
    tmp_dir = tmp_dir_obj.name

    tmp_path = Path(tmp_dir)
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()

    # Build pip download command
    cmd = [
        "pip",
        "download",
        "--dest",
        str(wheels_dir),
        "--python-version",
        python_version,
        "--implementation",
        "cp",
        "--only-binary=:all:",
    ]
    if platform:
        cmd.extend(["--platform", platform])

    pip_index_url = pkg_cfg.get("pip_index_url") or globals_cfg.get("pip_index_url")
    if pip_index_url:
        if isinstance(pip_index_url, list):
            for url in pip_index_url:
                cmd.extend(["--index-url", url])
        else:
            cmd.extend(["--index-url", pip_index_url])

    pip_extra_index_url = pkg_cfg.get("pip_extra_index_url") or globals_cfg.get(
        "pip_extra_index_url"
    )
    if pip_extra_index_url:
        if isinstance(pip_extra_index_url, list):
            for url in pip_extra_index_url:
                cmd.extend(["--extra-index-url", url])
        else:
            cmd.extend(["--extra-index-url", pip_extra_index_url])

    cmd.extend(pip_install)

    plat_str = platform or "any"
    print(
        f"  [pip] Downloading dependencies for {target_arch} ({plat_str})...",
        flush=True,
    )
    try:
        subprocess.check_call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as e:
        if platform:
            print(
                "  [pip] Retrying generic platform download...",
                flush=True,
            )
            cmd_retry = [
                "pip",
                "download",
                "--dest",
                str(wheels_dir),
                "--python-version",
                python_version,
                "--implementation",
                "cp",
                "--only-binary=:all:",
            ]
            if pip_index_url:
                if isinstance(pip_index_url, list):
                    for url in pip_index_url:
                        cmd_retry.extend(["--index-url", url])
                else:
                    cmd_retry.extend(["--index-url", pip_index_url])
            if pip_extra_index_url:
                if isinstance(pip_extra_index_url, list):
                    for url in pip_extra_index_url:
                        cmd_retry.extend(["--extra-index-url", url])
                else:
                    cmd_retry.extend(["--extra-index-url", pip_extra_index_url])
            cmd_retry.extend(pip_install)
            try:
                subprocess.check_call(
                    cmd_retry, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(f"pip download failed: {e}") from exc
        else:
            raise RuntimeError(f"pip download failed: {e}") from e

    # Extract wheels
    for whl in wheels_dir.glob("*.whl"):
        with zipfile.ZipFile(whl) as zf:
            zf.extractall(extract_dir)

    # Collect files to pack into the package
    pkg_name = pkg_cfg.get("name")
    dst_prefix = f"usr/share/{pkg_name}"

    # Walk extract_dir and populate extra_files
    for p in extract_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(extract_dir)
            full_dst = (Path(dst_prefix) / rel).as_posix()
            extra_files[full_dst] = to_unix(p)

    return extra_files


def _build_single_package_type(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-statements,too-many-branches
    pkg_cfg,
    p_type,
    target_arch,
    arch_version,
    common_metadata,
    base_dir,
    context,
):
    """Builds a single package type for a specific architecture."""
    args = context["args"]
    globals_cfg = context["globals_cfg"]
    name = pkg_cfg.get("name")

    # 1. Map target architecture to packaging architecture.
    #    NOTE: APK/IPK output here targets OpenWrt (which uses arch names like
    #    "x86_64" and "aarch64_cortex-a53"), NOT general-purpose Alpine Linux.
    #    The concrete arch is only kept for packages that ship native binaries;
    #    arch-independent payloads are normalised to noarch further below.
    norm_arch = target_arch.lower()
    if norm_arch in ["amd64", "x86_64"]:
        pkg_arch = "amd64" if p_type == "deb" else "x86_64"
    elif (
        norm_arch in ["arm64", "aarch64"]
        or norm_arch.startswith("aarch64_")
        or norm_arch.startswith("arm64_")
    ):
        if p_type == "deb":
            pkg_arch = "arm64"
        elif norm_arch in ["arm64", "aarch64"]:
            # Generic ARM64 with no concrete OpenWrt subtarget -> portable label.
            pkg_arch = "noarch"
        else:
            # Concrete OpenWrt arch (e.g. aarch64_cortex-a53): keep it verbatim
            # so packages carrying native binaries get the correct arch label.
            pkg_arch = norm_arch
    elif norm_arch == "arm" and p_type == "deb":
        # Termux 32-bit ARM Debian packages use Architecture: arm.
        pkg_arch = "arm"
    elif norm_arch in ["armhf", "armv7", "armv7l"] and p_type == "deb":
        pkg_arch = "armhf"
    elif p_type == "spk":
        pkg_arch = target_arch
    else:
        pkg_arch = "noarch" if p_type == "apk" else "all"

    # 2. Download and extract pip dependencies
    pip_files = _download_and_extract_pip_deps(pkg_cfg, p_type, target_arch, context)

    # 3. Resolve source build files
    source_files, _ = _resolve_source_builds(
        pkg_cfg, pkg_arch=target_arch, force=args.force
    )

    # 3b. Resolve github release files
    github_files, _ = _resolve_github_releases(
        pkg_cfg, pkg_arch=target_arch, force=args.force
    )

    # 3c. Resolve apk_source files (cached APK package downloads)
    apk_source_files = _resolve_apk_sources(pkg_cfg, force=args.force)

    # 4. Prepare payload
    data_files, scripts, conffiles, sysupgrade = _prepare_payload(
        base_dir, pkg_cfg, p_type, version=arch_version
    )
    data_files.update(source_files)
    data_files.update(github_files)
    data_files.update(apk_source_files)
    data_files.update(pip_files)

    # OpenWrt convention: an APK/IPK is arch-specific only if it actually ships
    # compiled binaries. If the assembled payload is entirely arch-independent
    # (scripts, Python, configs), keep it noarch even when a concrete target
    # arch was configured -- "if everything is noarch, keep it as it is".
    if p_type in ["apk", "ipk", "opk"] and pkg_arch != "noarch":
        if not _payload_has_native_binary(data_files):
            pkg_arch = "noarch"

    periodic_tasks = [
        PeriodicTask(
            name=t.get("name"),
            command=t.get("command"),
            schedule=t.get("schedule"),
        )
        for t in pkg_cfg.get("periodic_task", [])
    ]

    payload = {
        "data_files": data_files,
        "conffiles": conffiles,
        "scripts": scripts,
        "periodic_tasks": periodic_tasks,
        "executables": pkg_cfg.get("executables", []),
        "pyproject_path": context["pyproject_path"],
    }
    if p_type in ["ipk", "opk", "apk"]:
        payload["sysupgrade"] = sysupgrade

    metadata = common_metadata.copy()
    metadata["Architecture"] = pkg_arch

    # Priority for deb
    if p_type == "deb":
        metadata["Priority"] = pkg_cfg.get("priority", globals_cfg["priority"])

    # Depends
    if "depends" in pkg_cfg:
        deps = pkg_cfg["depends"]
        metadata["Depends"] = deps.get(p_type) if isinstance(deps, dict) else deps

    # 5. Build package
    if p_type == "deb":
        path, _ = DebPackager(metadata=metadata, payload=payload).build(
            force=args.force, output_dir=args.output_dir
        )
    elif p_type in ["ipk", "opk"]:
        path, _ = IpkPackager(metadata=metadata, payload=payload).build(
            force=args.force, output_dir=args.output_dir
        )
    elif p_type == "apk":
        apk_builder = getattr(args, "apk_builder", "apk-tools")
        path, _ = ApkPackager(metadata=metadata, payload=payload).build(
            force=args.force,
            output_dir=args.output_dir,
            builder=apk_builder,
            sdk_path=getattr(args, "openwrt_sdk", None),
            apk_tool_path=getattr(args, "apk_tool", None),
            apk_tools_version=getattr(args, "apk_tools_version", None),
        )
    elif p_type == "spk":
        path, _ = SpkPackager(metadata=metadata, payload=payload).build(
            force=args.force,
            output_dir=args.output_dir,
            os_min_ver=pkg_cfg.get("spk_os_min_ver", "7.0-40000"),
            run_as=pkg_cfg.get("spk_run_as", "package"),
        )
    else:
        raise ValueError(f"Unknown package type: {p_type}")

    # Store built package
    architectures = pkg_cfg.get("architectures", [pkg_cfg.get("architecture", "all")])
    if not isinstance(architectures, list):
        architectures = [architectures]

    key = f"{name}_{pkg_arch}" if len(architectures) > 1 else name
    context["built_packages"][key] = (path, p_type)


def _detect_rust_triple(pkg_cfg, target_arch, base_dir=None):
    """Detects the Rust target triple for a package.

    Checks each ``files`` entry: if the ``src`` path starts with
    ``target/<triple>/release/`` the triple is extracted directly.
    Falls back to mapping *target_arch* via ``_ARCH_TO_RUST_TRIPLE`` only
    when a Cargo.toml exists in *base_dir* (i.e. this is a Rust project).
    Returns ``None`` if no triple can be determined.
    """
    files_cfg = pkg_cfg.get("files", [])
    if isinstance(files_cfg, list):
        for f_cfg in files_cfg:
            src = f_cfg.get("src", "")
            parts = Path(src).parts
            # Expect: target/<triple>/release/<bin>
            if len(parts) >= 4 and parts[0] == "target" and parts[2] == "release":
                return parts[1]
    elif isinstance(files_cfg, dict):
        for src in files_cfg:
            parts = Path(src).parts
            if len(parts) >= 4 and parts[0] == "target" and parts[2] == "release":
                return parts[1]

    # Fall back to arch mapping only when this is actually a Rust project
    if base_dir is None or not (base_dir / "Cargo.toml").exists():
        return None
    return _ARCH_TO_RUST_TRIPLE.get(target_arch.lower())


def _run_rust_build(triple, base_dir):
    """Runs ``cargo zigbuild``, ``cross build``, or ``cargo build`` for *triple* inside *base_dir*.

    Prefers ``cargo-zigbuild`` when available for fast, Docker-free
    cross-compilation; falls back to ``cross`` (Docker-backed) and finally
    plain ``cargo`` for native / host builds.
    Raises ``RuntimeError`` on build failure.
    """
    cargo_toml = base_dir / "Cargo.toml"
    if not cargo_toml.exists():
        raise RuntimeError(f"Cargo.toml not found in {base_dir}; cannot run Rust build")

    if shutil.which("cargo-zigbuild") is not None:
        cmd = ["cargo", "zigbuild", "--release", "--target", triple]
    elif shutil.which("cross") is not None:
        cmd = ["cross", "build", "--release", "--target", triple]
    else:
        cmd = ["cargo", "build", "--release", "--target", triple]
    print(f"  [rust] {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=base_dir, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"Rust build failed (exit {result.returncode}): {' '.join(cmd)}"
        )


def _build_pkg(pkg_cfg, base_dir, context):
    # pylint: disable=too-many-locals
    """Builds a single package (DEB and/or IPK/APK)."""
    # Types must be explicitly listed (mandatory in pkg or global)
    types = pkg_cfg.get("types", context["globals_cfg"].get("types"))
    if not types:
        return

    if isinstance(types, str):
        types = [types]

    version = context["version"]
    timestamp = context["timestamp"]
    args = context["args"]
    globals_cfg = context["globals_cfg"]

    architectures = pkg_cfg.get("architectures", [pkg_cfg.get("architecture", "all")])
    if not isinstance(architectures, list):
        architectures = [architectures]

    for target_arch in architectures:
        # ── Rust build (auto-detected from file src paths or arch mapping) ──
        if not getattr(args, "no_rust_build", False):
            rust_triple = _detect_rust_triple(pkg_cfg, target_arch, base_dir)
            if rust_triple is not None:
                already_built = context.setdefault("rust_built_triples", set())
                if rust_triple not in already_built:
                    _run_rust_build(rust_triple, base_dir)
                    already_built.add(rust_triple)

        # Resolve source build version/files for this architecture
        _, source_version = _resolve_source_builds(
            pkg_cfg, pkg_arch=target_arch, force=args.force
        )
        # Resolve github release version/files for this architecture
        _, github_version = _resolve_github_releases(
            pkg_cfg, pkg_arch=target_arch, force=args.force
        )
        # Per-package explicit version (e.g. the upstream app version) overrides
        # the project version, but keeps the rolling build suffix (+TIMESTAMP) so
        # each rebuild still yields a fresh package revision (-rTIMESTAMP in APK).
        # Precedence: source / github release tag > explicit per-package version > project.
        explicit_version = _resolve_explicit_version(
            pkg_cfg, target_arch, version, force=args.force
        )
        arch_version = source_version or github_version or explicit_version or version

        common_metadata = {
            "Package": pkg_cfg.get("name"),
            "Version": arch_version,
            "Section": pkg_cfg.get("section", globals_cfg["section"]),
            "Maintainer": pkg_cfg.get("maintainer", globals_cfg["maintainer"]),
            "_timestamp": timestamp,
            "Description": pkg_cfg.get("description", ""),
        }

        for p_type in types:
            # Check for legacy aliases
            actual_type = "ipk" if p_type == "opk" else p_type
            _build_single_package_type(
                pkg_cfg,
                actual_type,
                target_arch,
                arch_version,
                common_metadata,
                base_dir,
                context,
            )


def build_command(args):
    # pylint: disable=too-many-locals,too-many-branches
    """Processes the 'build' command."""
    pyproject_path = find_project_file()
    if not pyproject_path:
        print("Error: pyproject.toml or Cargo.toml not found.")
        sys.exit(1)

    with open(pyproject_path, "rb") as f:
        pyproject_data = tomllib.load(f)
    config = pyproject_data.get("tool", {}).get("packman", {})
    if not config and pyproject_path.name == "Cargo.toml":
        config = (
            pyproject_data.get("package", {}).get("metadata", {}).get("packman", {})
        )

    version, timestamp = get_project_version(pyproject_path)
    globals_cfg = {
        "maintainer": config.get("maintainer", "Unknown <unknown@example.com>"),
        "section": config.get("section", "utils"),
        "priority": config.get("priority", "optional"),
        "types": config.get("types"),
        "pip_index_url": config.get("pip_index_url"),
        "pip_extra_index_url": config.get("pip_extra_index_url"),
    }

    context = {
        "version": version,
        "timestamp": timestamp,
        "args": args,
        "globals_cfg": globals_cfg,
        "built_packages": {},
        "pyproject_path": pyproject_path,
        "pyproject_data": pyproject_data,
    }

    packages = config.get("package", [])
    if getattr(args, "filter", None):
        try:
            pattern = re.compile(args.filter)
            packages = [pkg for pkg in packages if pattern.search(pkg.get("name", ""))]
        except re.error as e:
            print(f"Error: Invalid filter regex: {e}")
            sys.exit(1)

    if not packages:
        print("No packages defined in [tool.packman.package].")
    else:
        print(f"Building {version}:")
        for pkg_cfg in packages:
            name = pkg_cfg.get("name")
            types = pkg_cfg.get("types", globals_cfg.get("types"))
            if not types:
                print(f"  {name} (Error: No types specified)")
                continue
            if isinstance(types, str):
                types = [types]
            types_str = ", ".join(t.upper() for t in sorted(types))
            pkg_ver = _resolve_explicit_version(
                pkg_cfg, None, version, force=args.force
            )
            if pkg_ver:
                print(f"  {name} {pkg_ver} ({types_str})")
            else:
                print(f"  {name} ({types_str})")
            _build_pkg(pkg_cfg, pyproject_path.parent, context)

    if args.deploy:
        deploy_toml = Path.cwd() / "packman.toml"
        if not deploy_toml.exists():
            print("Error: packman.toml not found in working directory.")
            sys.exit(1)

        deploy_obj = Deployer(deploy_toml)
        deploy_obj.deploy(context["built_packages"], reinstall=args.reinstall)


def main():
    """Main entry point."""
    pyproject_path = find_project_file()
    version = packman_version
    if version == "VERSION_NOT_SET" and pyproject_path:
        version, _ = get_project_version(pyproject_path)
    if version == "VERSION_NOT_SET":
        version = os.environ.get("PACKMAN_VERSION", version)

    base_parser = argparse.ArgumentParser(add_help=False)
    base_parser.add_argument("--force", action="store_true", help="Force rebuild")
    base_parser.add_argument(
        "--reinstall", action="store_true", help="Force remote reinstallation"
    )
    base_parser.add_argument(
        "--deploy", action="store_true", help="Deploy packages after build"
    )
    base_parser.add_argument(
        "-o", "--output-dir", default="build", help="Output directory"
    )
    base_parser.add_argument(
        "--filter",
        help="Filter packages to be processed by name (supports regex)",
    )
    base_parser.add_argument(
        "--apk-builder",
        choices=["apk-tools", "sdk", "python"],
        default=os.environ.get("PACKMAN_APK_BUILDER", "apk-tools"),
        help=(
            "APK build method (default: apk-tools or PACKMAN_APK_BUILDER env var). "
            "'apk-tools' uses bundled apk-tools static binary or any apk-tools in the environment; "
            "'sdk' restricts lookup to the OpenWrt SDK specified via --openwrt-sdk or OPENWRT_SDK; "
            "'python' uses the built-in pure-Python fallback (produces legacy APK v2 format)"
        ),
    )
    base_parser.add_argument(
        "--apk-tool",
        metavar="PATH",
        help="Explicit path to the apk binary to use for APK building "
        "(overrides --apk-builder discovery; requires 'apk mkpkg' support)",
    )
    base_parser.add_argument(
        "--openwrt-sdk",
        metavar="PATH",
        help="Path to the OpenWrt SDK root (used when --apk-builder=sdk)",
    )
    base_parser.add_argument(
        "--apk-tools-version",
        metavar="TAG",
        help="apk-tools release tag to download when auto-installing "
        "(e.g. v3.0.6); defaults to the latest stable release",
    )
    base_parser.add_argument(
        "--no-rust-build",
        action="store_true",
        dest="no_rust_build",
        help=(
            "Skip the automatic Rust compilation step. "
            "Use this when binaries are pre-built by the CI pipeline "
            "before invoking packman."
        ),
    )

    parser = argparse.ArgumentParser(
        description="Packman: Build DEB and IPK packages.", parents=[base_parser]
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"packman {version}",
    )

    subparsers = parser.add_subparsers(dest="command", help="Commands (optional)")
    subparsers.add_parser(
        "build", help="Build packages (default)", parents=[base_parser]
    )

    args = parser.parse_args()

    if args.command in (None, "build"):
        build_command(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
