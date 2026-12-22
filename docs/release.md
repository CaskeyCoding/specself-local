# Local release candidate checks

`scripts/release_check.py` is the offline candidate gate for `specself-local`.
It audits the allowlisted public source tree, builds wheel and sdist archives,
rebuilds a wheel from the audited sdist, verifies byte-for-byte wheel parity
and RECORD hashes, creates a history-free source ZIP, and runs fresh-venv
end-to-end smoke checks (`init`, `doctor`, and full stdio MCP session).

Run from a checkout with Python 3.11+ on Windows, Linux, or macOS:

```console
python -m pytest -v
python scripts/release_check.py
```

## Tooling prerequisites

The checker validates minimum installed versions without downloading packages:
`build>=1.0`, `setuptools>=77`, `packaging>=23.0`, and `pyproject-hooks>=1.0`.
Tests require `pytest>=8.0`. Python must provide `venv` and its bundled `pip`.

## Allowlists & public mirror hygiene

- **Installed wheel (`WHEEL_FILES`):** Contains only the `specself` runtime
  package, pinned vendored validator/templates (`specself._vendor`), and
  `.dist-info` metadata and licenses. Tests, docs, CI, and scripts are never
  packaged into wheels.
- **Public source / mirror (`SOURCE_FILES` and `MANIFEST.in`):** Explicitly
  allowlists runtime code, build configuration, README, licenses, clean docs
  (`docs/002-local-contract.md`, `docs/release.md`), the test suite (`tests/`),
  GitHub Actions workflows (`.github/workflows/ci.yml`,
  `.github/workflows/publish.yml`), and `scripts/release_check.py`. Git
  history, private exports, obsolete fixtures, and unlisted files are strictly
  excluded.
- **Content scanning:** Every allowlisted file is scanned fail-closed for
  invalid UTF-8, NUL bytes, credential patterns, and local home-directory
  paths.
- **Pinned upstream provenance:** `server/_vendor/kit_validate.py`,
  `server/_vendor/LICENSE`, and the three templates under
  `server/_vendor/templates/` are verified against their pinned SHA-256 digests
  from commit `5b22bd90801c4964657d7453def715d19aa7fb7c`.

## Publishing

Tagged releases (`v*`) are published via `.github/workflows/publish.yml` using
PyPI OIDC Trusted Publishing (no stored PyPI API tokens). Running
`scripts/release_check.py` locally never uploads or publishes anything and
writes candidate outputs only to ignored `dist/release-check/`.
