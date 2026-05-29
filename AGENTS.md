# AI Agent Instructions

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
