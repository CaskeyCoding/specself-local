# Explicit local MCP contract

This local package never reads cloud configuration, ambient environment
variables, or credentials.

## Selection & layout boundaries

A launch selects at most 100 Markdown paths, each at most 64 KiB, with at most
2 MiB total. Relative selectors use canonical lowercase ASCII names (at most
240 characters) across `vision.md`, `aspirational.md`, `principles/<domain>/`,
`goals/`, `areas/`, `projects/`, `habits/`, and `journal/`. Journal selection
requires an explicit calendar boundary (`--journal-since YYYY-MM-DD` or rolling
`--journal-days N`). Policy manifests (`--policy-file`) are read through the
same confined handle layer.

`specself-starter` repositories (`your-life/`) are supported via `--layout auto`
(default), `--layout starter`, `--layout flat`, or consistent `your-life/`
selector prefixes.

## Confinement & snapshot invariants

- **Cross-platform confined reads and init:** Windows x64/ARM64 (local NTFS and
  ReFS Dev Drives), Linux, and macOS. Symlinks, junctions, OneDrive/cloud
  reparse points, hardlinks, network drives, and case-sensitive Windows
  directories fail closed with static, path-free diagnostics.
- **Windows editor read-sharing:** Ancestor directories always hold
  `FILE_SHARE_READ`-only handles, blocking directory rename, deletion, and
  transient `FSCTL_SET_REPARSE_POINT` swaps. Regular files prefer
  `FILE_SHARE_READ` and fall back to `FILE_SHARE_READ | FILE_SHARE_WRITE`
  (still denying `FILE_SHARE_DELETE`) only when an editor already holds a write
  handle; two full bounded reads with SHA-256 content-hash verification and
  pre/mid/post metadata checks fail closed on any concurrent edit.
- **Unchanged starter validator:** `server/_vendor/kit_validate.py` receives
  only the in-memory `SnapshotPath` of selected bytes. Unselected referenced
  artifacts are never read; valid external refs emit redacted warnings rather
  than blocking valid partial selections, while malformed refs still fail
  validation.
- **Actionable redacted diagnostics & fail-fast MCP startup:** Static schema
  field names, required headings, enum names, and caller-selected relative
  paths are preserved while user values and private dates are strictly
  redacted. `specself mcp` validates the snapshot at startup and exits non-zero
  if invalid.

## Read-only MCP surface

All MCP tools (`get_principles`, `get_principle`, `get_vision`, `get_goals`,
`get_goal`, `get_areas`, `get_area`, `get_projects`, `get_project`,
`get_habits`, `get_habit`, `recent_journal`, `get_coherence`) are strictly
read-only and return `content_origin: "user-data"`. `initialize` returns
`instructions` stating the SpecSelf one rule (human decides and authors).
`tools/list` accepts the optional `cursor` parameter per MCP `2025-06-18`.
