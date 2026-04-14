# AI Agent Instructions

To ensure project quality and avoid CI/CD pipeline failures, all AI agents and contributors must follow the established quality standards.

## Mandatory QA Steps
Before committing any changes, you **MUST** run the full suite of local checks as documented in the **[Development](README.md#development)** section of the README.

Key requirements for a successful commit:
1. **Perfect Linting**: `pylint` must report a **10/10** score.
2. **Formatting**: Code must be formatted with `black`.
3. **Tests & Coverage**: All tests must pass, and total coverage must be above **60%**.
4. **Build Integrity**: Packages must build successfully using `packman build`.
5. **Documentation**: Update `README.md` whenever user-level configuration or command-line interface changes.

Refer to [README.md](README.md) for the exact commands and environment setup.
