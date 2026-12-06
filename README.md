# Packman

[![CI](https://github.com/kzagar/packman/actions/workflows/ci.yml/badge.svg)](https://github.com/kzagar/packman/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/release/python-3110/)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)
[![Pylint](https://img.shields.io/badge/pylint-10.0-brightgreen.svg)](https://www.pylint.org/)
[![Coverage](https://img.shields.io/badge/coverage-%3E60%25-brightgreen.svg)](https://pytest-cov.readthedocs.io/en/latest/)
[![Checked with: uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

Consolidated package management tool for building Debian (.deb) and OpenWrt (.ipk) packages.


## Features

- **Single Configuration**: Define multiple packages in a single `pyproject.toml`.
- **Advanced Scheduling**: Supports `deterministic-hourly`, `deterministic-daily`, and `deterministic-weekly` schedules. 
  - Daily and weekly schedules favor night time (11 PM - 5 AM) with an 80% probability.
- **CI/CD Friendly**: Designed for automation with consistent versioning and stable builds.

## Installation

```bash
uv tool install .
```

To force-reinstall after changes:
```bash
uv tool install --force .
```

## Usage

### Building Packages

Define your packages in `pyproject.toml`. Because `tool.packman.package` is defined with double brackets (`[[ ]]`), it acts as an array of tables in TOML, allowing you to configure multiple packages. Sub-tables (like `files`, `wrapper`) always apply to the **most recently declared** `[[tool.packman.package]]` above them.

Global settings defined directly under `[tool.packman]` (like `maintainer`, `section`, or default `types`) serve as defaults for all packages, unless specifically overridden within a package definition.

```toml
[tool.packman]
maintainer = "Your Name <you@example.com>"
types = ["deb", "ipk"]

# ==========================================
# First Package
# ==========================================
[[tool.packman.package]]
name = "my-package"
description = "A sample package"
# types = ["ipk"] # Optional override

[tool.packman.package.files]
"src/my_app" = "/usr/share/my-package"

[[tool.packman.package.wrapper]]
name = "my-app"
module = "my_app.main"

[[tool.packman.package.periodic_task]]
name = "daily-sync"
command = "/usr/bin/my-app sync"
schedule = "deterministic-daily"

[tool.packman.package.scripts.deb]
postinst = "scripts/postinst-deb"

[tool.packman.package.scripts.ipk]
postinst = "scripts/postinst-ipk"

# ==========================================
# Second Package
# ==========================================
[[tool.packman.package]]
name = "my-other-package"
description = "Another sample package"
types = ["deb"] # Override to only build a deb package

[tool.packman.package.files]
"src/other_app" = "/usr/share/my-other-package"

[[tool.packman.package.wrapper]]
name = "my-other-app"
module = "other_app.main"
```

Then run:

```bash
packman
```

By default, packages are built and saved in the `build/` subdirectory. This directory will be automatically created if it does not exist. You can customize the output folder using the `-o` or `--output-dir` flag:

```bash
packman -o custom-output-dir
```

## Rust Projects

Packman supports **Rust/Cargo projects** in addition to Python. Point the project file discovery at a `Cargo.toml` and define packages under `[tool.packman]` (TOML table, read directly by packman) or `[package.metadata.packman]` (the standard Cargo metadata location).

### Auto-compilation

When packman finds a `files` entry whose `src` starts with `target/<triple>/release/`, it **automatically builds the binary** before packaging:

```bash
cross build --release --target <triple>   # if 'cross' is on PATH
cargo build --release --target <triple>   # otherwise (host build only)
```

The triple is derived from the `src` path first; if all `src` paths are non-Cargo outputs (e.g. config files), packman falls back to mapping the package `architecture` value via a built-in arch→triple table (e.g. `aarch64_cortex-a53` → `aarch64-unknown-linux-musl`, `amd64` → `x86_64-unknown-linux-musl`, `arm` / `armhf` / `armv7` → `armv7-unknown-linux-musleabihf`). For `.deb` targets, `arm` preserves `Architecture: arm` (Termux 32-bit ARM), whereas `armhf` / `armv7` maps to `Architecture: armhf` (Debian/Ubuntu).

Each unique triple is built only once even when multiple packages share the same target.

### Example `Cargo.toml`

```toml
[tool.packman]
maintainer = "You <you@example.com>"
section = "net"

# OpenWrt / AArch64 APK
[[tool.packman.package]]
name = "myapp"
types = ["apk"]
architectures = ["aarch64_cortex-a53"]

[[tool.packman.package.files]]
src = "target/aarch64-unknown-linux-musl/release/myapp"
dst = "/usr/bin/myapp"

# x86-64 Linux DEB
[[tool.packman.package]]
name = "myapp"
types = ["deb"]
architectures = ["amd64"]

[[tool.packman.package.files]]
src = "target/x86_64-unknown-linux-musl/release/myapp"
dst = "/usr/bin/myapp"
```

### Skipping the build step

When your CI pipeline compiles binaries before invoking packman, pass `--no-rust-build` to skip the automatic compilation step:

```bash
packman build --no-rust-build
```

## Downloading Binaries from GitHub / GitLab Releases

Packages can include binaries downloaded automatically from a GitHub or GitLab releases page. Add a `github_release` key to any `[[tool.packman.package]]` entry:

```toml
[[tool.packman.package]]
name = "caddy"
description = "Caddy Web Server"
types = ["apk"]
architecture = "aarch64_cortex-a53"

[tool.packman.package.github_release]
url = "https://github.com/caddyserver/caddy/releases"
asset = "caddy_{version}_linux_{arch}.tar.gz"
extract = "caddy"          # file to extract from the archive
install = "/usr/bin/caddy" # destination inside the package
# version = "v2.9.1"       # pin a specific release; omit for latest
```

The resolved release tag is automatically used as the package version (e.g. `2.11.3`), replacing the git-derived timestamp version.

### Asset pattern placeholders

| Placeholder | Replaced with |
|---|---|
| `{version}` | Release tag without `v` prefix (e.g. `2.11.3`) |
| `{tag}` | Full release tag (e.g. `v2.11.3`) |
| `{arch}` | Architecture mapped from the package `architecture` field |

### Architecture mapping

`{arch}` is resolved from the package `architecture` field using one of two style maps:

| `arch_style` | `aarch64` / `aarch64_cortex-a53` | `x86_64` | `armv7` |
|---|---|---|---|
| `"go"` (default) | `arm64` | `amd64` | `arm` |
| `"linux"` | `aarch64` | `x86_64` | `armv7` |

Vendor-qualified names (e.g. `aarch64_cortex-a53`) are matched by stripping the vendor suffix. Set `arch_style = "linux"` for Alpine/OpenWrt-style asset names, or use `arch = "..."` to override completely:

```toml
[tool.packman.package.github_release]
url = "..."
asset = "tool_{version}_linux_{arch}.tar.gz"
arch_style = "linux"   # use x86_64/aarch64 instead of amd64/arm64
extract = "tool"
install = "/usr/bin/tool"
```

### APK package architecture (OpenWrt, not Alpine)

Packman's APK output targets **OpenWrt**, which uses arch names such as
`x86_64` and `aarch64_cortex-a53` — *not* general-purpose Alpine Linux. (IPK,
the legacy OpenWrt format, is treated the same way.)

The architecture written into the package follows the OpenWrt convention based
on the package's **contents**, not just its configured `architecture`:

- A package is labelled with its concrete arch (e.g. `aarch64_cortex-a53`)
  **only if it actually ships a native ELF binary** (an executable or shared
  object).
- If the payload is entirely arch-independent (scripts, Python, configs), the
  package is labelled `noarch` even when `architecture` is set — *if everything
  is noarch, it stays noarch*.

So set `architecture` to the OpenWrt target (e.g. `aarch64_cortex-a53`) for
packages that bundle compiled binaries; arch-independent packages can omit it
and will be published as `noarch`.

### Repacking multiple files from an archive

Use a `files` dict to extract and place several files from a single archive:

```toml
[tool.packman.package.github_release]
url = "https://github.com/example/tool/releases"
asset = "tool_{version}_linux_{arch}.tar.gz"

[tool.packman.package.github_release.files]
"tool"        = "/usr/bin/tool"
"tool.conf"   = "/etc/tool/tool.conf"
"LICENSE"     = "/usr/share/doc/tool/LICENSE"
```

Keys are matched against archive members by exact path, basename, or path suffix (e.g. `"bin/tool"` matches `tool-v2/bin/tool`).

## Compiling from Source

Packages can be compiled directly from a Git repository or source checkout. Add a `source` (or `git_source`) table to `[[tool.packman.package]]`:

```toml
[[tool.packman.package]]
name = "tailscale"
description = "Tailscale client and daemon"
types = ["apk"]
architectures = ["arm64"]

[tool.packman.package.source]
url = "https://github.com/tailscale/tailscale"
# version = "v1.102.4"     # optional: tag/commit/branch; omit or use "latest" for latest release
build = "CGO_ENABLED=0 GOOS=linux GOARCH={go_arch} GOARM64=v8.0 go build -trimpath -ldflags='-s -w -buildid= -X tailscale.com/version.longStamp={version} -X tailscale.com/version.shortStamp={version}' -o {output_dir}/tailscale ./cmd/tailscale && CGO_ENABLED=0 GOOS=linux GOARCH={go_arch} GOARM64=v8.0 go build -trimpath -ldflags='-s -w -buildid= -X tailscale.com/version.longStamp={version} -X tailscale.com/version.shortStamp={version}' -o {output_dir}/tailscaled ./cmd/tailscaled"
files = { "tailscale" = "/usr/sbin/tailscale", "tailscaled" = "/usr/sbin/tailscaled" }
```

### Build Command Placeholders

| Placeholder | Replaced with |
|---|---|
| `{arch}` | Target package architecture |
| `{go_arch}` / `{goarch}` | Go architecture (e.g. `arm64`, `amd64`, `arm`, `386`) |
| `{version}` | Version tag without `v` prefix |
| `{tag}` | Full version tag (e.g. `v1.102.4`) |
| `{output_dir}` | Staging directory path for build artifacts |


### GitLab releases

GitLab release pages are supported with the same config:

```toml
[tool.packman.package.github_release]
url = "https://gitlab.alpinelinux.org/alpine/apk-tools/-/releases"
asset = "apk.static ({arch})"
arch_style = "linux"
install = "/usr/sbin/apk.static"
```

### Caching

Assets are cached under `~/.local/share/packman/downloads/`. On subsequent builds the cached file is reused. Pass `--force` to re-download.

### Signature verification (cosign)

When a release contains a `{asset}.sig` and `{asset}.pem` asset pair (Sigstore keyless signing, used by projects like Caddy), packman verifies the signature automatically before caching using `cosign verify-blob`. If `cosign` is not installed a warning is printed and the download proceeds without verification.

## Downloading and Extracting Files from APK Packages

Packages can also extract files directly from Alpine `.apk` packages hosted at arbitrary URLs. Add an `apk_source` key to any `[[tool.packman.package]]` entry.

This can be a single table or an array of tables:

```toml
[[tool.packman.package]]
name = "my-texlive"
description = "TeX Live tools"
types = ["apk"]

# Single file extraction
[[tool.packman.package.apk_source]]
url = "https://example.com/repo/texlive-1.0.apk"
extract = "usr/bin/pdflatex"
install = "/usr/bin/pdflatex"

# Multiple files extraction
[[tool.packman.package.apk_source]]
url = "https://example.com/repo/texlive-1.0.apk"
[tool.packman.package.apk_source.files]
"usr/bin/pdflatex" = "/usr/bin/pdflatex"
"tex.fmt"          = "/usr/share/texmf/tex.fmt"
```

APKs are downloaded and cached under `~/.local/share/packman/downloads/apk-packages/`. Use `--force` to bypass this cache and force re-downloading.

## Command-Line Wrappers

Packman can automatically generate shell wrappers for your Python modules and place them in `/usr/bin`. This is useful for exposing CLI tools installed in `/usr/share/`.

```toml
[[tool.packman.package.wrapper]]
name = "my-app"           # Name of the wrapper script
module = "my_app.main"    # Python module to execute (python3 -m <module>)
# pythonpath = "/usr/share/my-package" # Optional: defaults to /usr/share/<package-name>
# dst = "/usr/bin/my-app" # Optional: destination path in the package
```

The generated wrapper script handles setting up the `PYTHONPATH` correctly:

```bash
#!/bin/sh
export PYTHONPATH=$PYTHONPATH:/usr/share/my-package
python3 -m my_app.main "$@"
```

## Persistence (OpenWRT/IPK)

Packman automatically handles persistence of configuration files and tasks across system upgrades (e.g., `sysupgrade` on OpenWRT).

- **Files**: Any files listed in `conffiles` and the `sysupgrade` key in `pyproject.toml` are automatically added to `/etc/sysupgrade.conf` during installation, via a self-deleting `/etc/uci-defaults/` hook that runs on first boot after a firmware flash.
- **Cron Tasks**: Periodic task cron entries are written directly by the `postinst` script into `/etc/crontabs/root` (using an idempotent `grep -qF || echo >> ...` check). This avoids the uci-defaults self-deletion race and ensures the entry is present immediately after installation.
- **Cron Persistence Caveat**: `/etc/crontabs/root` is **not** automatically preserved across `sysupgrade`. After a firmware upgrade, packages must be reinstalled (which re-runs `postinst`) to restore cron entries. If you want the file preserved without reinstalling, add `/etc/crontabs/root` manually to `/etc/sysupgrade.conf`.

For more information, see:
- [OpenWRT Sysupgrade Technical Reference](https://openwrt.org/docs/techref/sysupgrade)
- [UCI-Defaults Developer Guide](https://openwrt.org/docs/guide-developer/uci-defaults)
- [Keeping Settings After Flash](https://openwrt.org/docs/guide-user/installation/generic.sysupgrade)

## Scheduling Logic

Packman supports deterministic schedules based on the task name hash:
- `deterministic-hourly`: Random minute (0-59).
- `deterministic-daily`: Random minute and hour. Hours 23, 0, 1, 2, 3, 4 have an 80% weight.
- `deterministic-weekly`: Random minute, hour (night-weighted), and day of the week.

## Deployment

Packman can automate the deployment of built packages to remote hosts using the `--deploy` flag.

### usage

```bash
packman --deploy [--reinstall]
```

This command will:
1. Build (or skip if up-to-date) all packages defined in `pyproject.toml`.
2. Look for a `packman.toml` file in the current directory.
3. Transfer, install, and run post-install scripts on the configured hosts.

The optional `--reinstall` flag forces the reinstallation of packages even if the same version is already installed (`--force-all` for DEB, `--force-reinstall` for IPK, and `apk del` followed by `apk add` for APK).

### packman.toml

The deployment configuration defines hosts and which packages should be deployed to them.

```toml
# Host definitions
[hosts.router]
addr = "192.0.2.1"
port = 2222
user = "root"
type = "ipk" # or "deb"
# scp_args = ["-scp"] # Optional

[hosts.cloud-vm]
putty_id = "my-cloud-vm" # Use Putty session name on Windows
type = "deb"

# Package to host mapping
[package.my-package]
hosts = ["router", "cloud-vm"]
script = "my-app --version" # Optional post-install script
```

**OS-Aware Connections**:
- On **Windows**: Packman uses `plink` and `pscp`. If `putty_id` is specified, it uses that session. For `ipk` types, it automatically adds the `-scp` flag to `pscp`.
- On **Linux/macOS**: Packman uses standard `ssh` and `scp`.

## Windows

Packman runs on Windows but **APK building requires WSL** — `apk.static` is a Linux binary that cannot execute natively on Windows. The pure-Python fallback (`--apk-builder python`) produces APK v2 archives that OpenWrt 25+ (APK v3) rejects with `unexpected end of file`.

Install packman inside WSL and run all APK builds from there:

```bash
# In WSL
uv tool install /mnt/c/Users/<you>/Projects/packman
cd /mnt/c/Users/<you>/Projects/<project>
packman --deploy --reinstall
```

DEB builds and deployment (SSH/SCP via `plink`/`pscp`) still work natively on Windows.

## Development

Ensure you have `uv` installed.

### Setup
```bash
uv sync
```

### Running Local Checks

```bash
# 1. Linting (must be 10/10)
uv run pylint src tests

# 2. Formatting
uv run black .

# 3. Unit tests & Coverage (must be > 60%)
uv run pytest --cov=packman --cov-fail-under=60 tests/
```
