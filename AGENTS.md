# AI Agent Instructions

**Read [README.md](README.md) before making any changes.** It documents user-facing features, configuration, CLI flags, and platform-specific constraints (including the WSL requirement for APK builds on Windows).

To ensure project quality and avoid CI/CD pipeline failures, all AI agents and contributors must follow the established quality standards.

## Mandatory QA Steps
Before committing any changes, you **MUST** run the full suite of local checks as documented in the **[Development](README.md#development)** section of the README.

Key requirements for a successful commit:
1. **Perfect Linting**: `uv run pylint src tests` must report a **10/10** score.
2. **Formatting**: `uv run black --check .` must pass (run `uv run black .` to fix).
3. **Tests & Coverage**: `uv run pytest --cov=packman --cov-fail-under=60 tests/` must pass with coverage > 60%.
4. **Build Integrity**: `packman build` must complete without errors.
5. **Documentation**: Update `README.md` whenever user-level configuration or command-line interface changes.

Refer to [README.md](README.md) for the exact commands and environment setup.

## APK Build Notes

- `--apk-builder apk-tools` (default) auto-downloads `apk.static` from apk-tools releases to `~/.local/share/packman/apk.static` on first use. Use `--apk-tools-version TAG` to pin a version.
- APK packages are always built as `noarch` arch. The filename convention is `name_version_noarch.apk`.
- APK v3 clients request packages as `name-version.apk` (dash-separated, no arch suffix); `repo-indexer` creates the necessary symlinks when indexing.
- Test APK packages on router: `scp -P 2222 pkg_noarch.apk root@192.0.2.1:/www/repo/apk/noarch/` (or use `repo.example.com` instead of `192.0.2.1` if unreachable) then `repo-indexer /www/repo/apk/noarch` then `apk add <name>`.

## APT Repository Configuration (Ubuntu/Debian)

Packages built with packman are hosted at `https://repo.example.com/repo/apt` (aliased as `repo.example.com`).

### Importing the Repository Signing Key

To verify package signatures and avoid "Missing key 0000000000000000" errors, import the repository's GPG key.

**Option 1: Using apt-key (older systems):**

```bash
curl -fsSL https://repo.example.com/repo/apt/repo.gpg | sudo apt-key add -
sudo apt-key list | grep -i example
```

**Option 2: Modern APT with signed-by (Ubuntu 22.04+):**

```bash
# Download and convert to binary format (required for signed-by)
curl -fsSL https://repo.example.com/repo/apt/repo.gpg | sudo gpg --dearmor -o /usr/share/keyrings/example-repo-archive-keyring.gpg

# Verify the key ID (should be 0000000000000000)
sudo gpg --show-keys /usr/share/keyrings/example-repo-archive-keyring.gpg
```

**Note:** The key *must* be dearmored (converted to binary `.gpg` format) for the `signed-by=` directive in sources.list to work.

### Adding the Repository Source

Create `/etc/apt/sources.list.d/example.sources` with:

```
Types: deb
URIs: https://repo.example.com/repo/apt
Suites: ./
Signed-By: /usr/share/keyrings/example-repo-archive-keyring.gpg
```

Or use the legacy format in `/etc/apt/sources.list.d/example.list`:

```
deb [signed-by=/usr/share/keyrings/example-repo-archive-keyring.gpg] https://repo.example.com/repo/apt ./
```

Then update:

```bash
sudo apt update
```

**Note:** `repo.example.com` and `repo.example.com` are the same host; use the HTTPS URL for security.
