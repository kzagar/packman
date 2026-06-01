"""CLI interface for packman."""

import argparse
import os
import sys
from pathlib import Path

import tomllib

from . import __version__ as packman_version
from .builder import DebPackager, IpkPackager, ApkPackager, PeriodicTask
from .deployer import Deployer
from .downloader import fetch_github_binary
from .utils import get_project_version, to_unix


def find_pyproject():
    """Finds pyproject.toml in current or parent directories."""
    curr = Path.cwd()
    while curr != curr.parent:
        p = curr / "pyproject.toml"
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
            f'python3 -m {w_module} "$@"\n'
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
            if k not in ["deb", "ipk", "opk", "apk"]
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


def _build_pkg(pkg_cfg, base_dir, context):
    """Builds a single package (DEB and/or IPK)."""
    # pylint: disable=too-many-locals
    name = pkg_cfg.get("name")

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

    pkg_arch = pkg_cfg.get("architecture", "all")
    github_files, github_version = _resolve_github_releases(
        pkg_cfg, pkg_arch=pkg_arch, force=args.force
    )
    if github_version:
        version = github_version

    periodic_tasks = [
        PeriodicTask(
            name=t.get("name"), command=t.get("command"), schedule=t.get("schedule")
        )
        for t in pkg_cfg.get("periodic_task", [])
    ]

    common_metadata = {
        "Package": name,
        "Version": version,
        "Section": pkg_cfg.get("section", globals_cfg["section"]),
        "Architecture": pkg_cfg.get("architecture", "all"),
        "Maintainer": pkg_cfg.get("maintainer", globals_cfg["maintainer"]),
        "_timestamp": timestamp,
        "Description": pkg_cfg.get("description", ""),
    }

    if "deb" in types:
        data_files, scripts, conffiles, _ = _prepare_payload(base_dir, pkg_cfg, "deb")
        data_files.update(github_files)
        payload = {
            "data_files": data_files,
            "conffiles": conffiles,
            "scripts": scripts,
            "periodic_tasks": periodic_tasks,
            "executables": pkg_cfg.get("executables", []),
            "pyproject_path": context["pyproject_path"],
        }
        metadata = common_metadata.copy()
        metadata["Priority"] = pkg_cfg.get("priority", globals_cfg["priority"])
        if "depends" in pkg_cfg:
            deps = pkg_cfg["depends"]
            metadata["Depends"] = deps.get("deb") if isinstance(deps, dict) else deps

        path, _ = DebPackager(metadata=metadata, payload=payload).build(
            force=args.force, output_dir=args.output_dir
        )
        context["built_packages"][name] = (path, "deb")
    if "ipk" in types or "opk" in types:
        p_type = "ipk" if "ipk" in types else "opk"
        (
            data_files,
            scripts,
            conffiles,
            sysupgrade,
        ) = _prepare_payload(base_dir, pkg_cfg, p_type)
        data_files.update(github_files)
        payload = {
            "data_files": data_files,
            "conffiles": conffiles,
            "sysupgrade": sysupgrade,
            "scripts": scripts,
            "periodic_tasks": periodic_tasks,
            "executables": pkg_cfg.get("executables", []),
            "pyproject_path": context["pyproject_path"],
        }
        metadata = common_metadata.copy()
        if "depends" in pkg_cfg:
            deps = pkg_cfg["depends"]
            metadata["Depends"] = deps.get(p_type) if isinstance(deps, dict) else deps

        path, _ = IpkPackager(metadata=metadata, payload=payload).build(
            force=args.force, output_dir=args.output_dir
        )
        context["built_packages"][name] = (path, p_type)
    if "apk" in types:
        (
            data_files,
            scripts,
            conffiles,
            sysupgrade,
        ) = _prepare_payload(base_dir, pkg_cfg, "apk", version=version)
        data_files.update(github_files)
        payload = {
            "data_files": data_files,
            "conffiles": conffiles,
            "sysupgrade": sysupgrade,
            "scripts": scripts,
            "periodic_tasks": periodic_tasks,
            "executables": pkg_cfg.get("executables", []),
            "pyproject_path": context["pyproject_path"],
        }
        metadata = common_metadata.copy()
        if "depends" in pkg_cfg:
            deps = pkg_cfg["depends"]
            metadata["Depends"] = deps.get("apk") if isinstance(deps, dict) else deps

        apk_builder = getattr(args, "apk_builder", "apk-tools")
        path, _ = ApkPackager(metadata=metadata, payload=payload).build(
            force=args.force,
            output_dir=args.output_dir,
            builder=apk_builder,
            sdk_path=getattr(args, "openwrt_sdk", None),
            apk_tool_path=getattr(args, "apk_tool", None),
            apk_tools_version=getattr(args, "apk_tools_version", None),
        )
        context["built_packages"][name] = (path, "apk")


def build_command(args):
    """Processes the 'build' command."""
    pyproject_path = find_pyproject()
    if not pyproject_path:
        print("Error: pyproject.toml not found.")
        sys.exit(1)

    with open(pyproject_path, "rb") as f:
        config = tomllib.load(f).get("tool", {}).get("packman", {})

    version, timestamp = get_project_version(pyproject_path)
    globals_cfg = {
        "maintainer": config.get("maintainer", "Unknown <unknown@example.com>"),
        "section": config.get("section", "utils"),
        "priority": config.get("priority", "optional"),
        "types": config.get("types"),
    }

    context = {
        "version": version,
        "timestamp": timestamp,
        "args": args,
        "globals_cfg": globals_cfg,
        "built_packages": {},
        "pyproject_path": pyproject_path,
    }

    packages = config.get("package", [])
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
    pyproject_path = find_pyproject()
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
    base_parser.add_argument("--output-dir", help="Output directory")
    base_parser.add_argument(
        "--apk-builder",
        choices=["apk-tools", "sdk", "python"],
        default="apk-tools",
        help=(
            "APK build method (default: apk-tools). "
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
