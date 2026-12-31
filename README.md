# SpecSelf local (`specself-local`)

<!-- mcp-name: ai.specself/specself-local -->

[![CI](https://github.com/CaskeyCoding/specself-local/actions/workflows/ci.yml/badge.svg)](https://github.com/CaskeyCoding/specself-local/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/specself-local)](https://pypi.org/project/specself-local/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/specself-local/)
[![License: MIT](https://img.shields.io/github/license/CaskeyCoding/specself-local)](LICENSE)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-ai.specself%2Fspecself--local-blue)](https://registry.modelcontextprotocol.io/v0.1/servers/ai.specself%2Fspecself-local/versions/latest)
[![Listed in ToolIndex](https://toolindex.org/badges/specself-local.svg)](https://toolindex.org/tools/specself-local/)
[![Glama](https://img.shields.io/badge/Glama-specself--local-blue)](https://glama.ai/mcp/servers/CaskeyCoding/specself-local)
[![mcptry](https://img.shields.io/badge/mcptry-specself--local-blue)](https://mcptry.com/servers/ai.specself/specself-local)

[![SpecSelf Local MCP server](https://mcprush.com/badge/specself-local-mcp/card.svg)](https://toolindex.org/tools/specself-local)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-caskeycoding-specself-local-cbd6353c/badge.svg)](https://www.tensorblock.co/mcp/servers/github-caskeycoding-specself-local-cbd6353c)

`specself-local` is a local CLI and read-only MCP server for explicitly selected
[SpecSelf](https://specself.ai) Markdown files, built to pair directly with the
[specself-starter](https://github.com/CaskeyCoding/specself-starter) life
operating system kit. It requires Python 3.11+ and has zero runtime
dependencies, no network transport, no cloud authentication, and no
environment-selected corpus.

Give your AI client a small, deliberate, read-only slice of your principles,
vision, goals, areas, projects, habits, and journal while keeping your source
Markdown under your control. Every MCP session advertises the SpecSelf **one
rule** via `initialize.instructions`: *the human decides and authors; the agent
organizes, connects, surfaces, and challenges*.

> Your MCP client may send selected content to its model provider. Local storage
> and read-only access do not imply on-device model processing. The local-only
> and no-network guarantees apply strictly to the `specself-local` CLI and MCP
> server runtime; viewing this rendered README on GitHub (directly or via
> GitHub's Camo image proxy) or PyPI (directly or via a PyPI platform image
> proxy) causes your browser or the platform image proxy to fetch the badge SVGs
> above from five external hosts: `github.com`, `img.shields.io`,
> `toolindex.org`, `mcprush.com`, and `mcp-index.tensorblock.co`.

## Quick start

### Install from PyPI

```bash
python -m pip install specself-local
```

Or run directly with `uvx` without installing or cloning `specself-starter`:

```bash
# Preview policy JSON + Codex CLI config (dry-run by default; never reads note contents)
uvx --from specself-local specself setup --corpus /path/to/notes --select goal-alpha.md --client codex

# Write specself-policy.json and print registration for Codex, Claude Code, or Cursor
uvx --from specself-local specself setup --corpus /path/to/notes --select goal-alpha.md --client codex --write
uvx --from specself-local specself setup --corpus /path/to/notes --select goal-alpha.md --client claude-code
uvx --from specself-local specself setup --corpus /path/to/notes --select goal-alpha.md --client cursor
```

`specself setup` generates copyable client configs for **Codex** (`~/.codex/config.toml` and `codex mcp add`), **Claude Code** (`claude mcp add` and `.mcp.json`), and **Cursor** (`.cursor/mcp.json`). Pass `--launcher specself` (or `--specself-bin /path/to/specself`) if you prefer an installed executable over `uvx`. Existing policy and config files are never overwritten unless you pass `--force`, and `.sensitive/` or symlinked paths are always refused.

### Direct GitHub Release wheel or pinned tag fallback

You can also install directly from a [GitHub Release](https://github.com/CaskeyCoding/specself-local/releases) wheel into a dedicated virtual environment (zero runtime dependencies):

On macOS or Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install https://github.com/CaskeyCoding/specself-local/releases/download/v0.3.3/specself_local-0.3.3-py3-none-any.whl
```

On Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install https://github.com/CaskeyCoding/specself-local/releases/download/v0.3.3/specself_local-0.3.3-py3-none-any.whl
```

Or install from a pinned GitHub release tag (for example `v0.3.3`):

```bash
python -m pip install git+https://github.com/CaskeyCoding/specself-local.git@v0.3.3
```

Then run over stdio or register the installed `specself` executable path in Claude Code (on Windows, use `C:\path\to\.venv\Scripts\specself.exe`):

```bash
# Run over stdio with a policy manifest
/path/to/.venv/bin/specself mcp /path/to/specself-starter --policy-file /path/to/specself-policy.json

# Register in Claude Code
claude mcp add --transport stdio specself -- /path/to/.venv/bin/specself mcp /path/to/specself-starter --policy-file /path/to/specself-policy.json
```

Or pass explicit selectors and a rolling journal window directly:

```bash
claude mcp add --transport stdio specself -- /path/to/.venv/bin/specself mcp /path/to/specself-starter --allow vision.md --allow principles/core/example.md --allow journal/2026-10-10.md --journal-days 14
```

### Offline / local wheel install

Download the audited wheel and `SHA256SUMS.txt` from [GitHub Releases](https://github.com/CaskeyCoding/specself-local/releases), verify the SHA-256 hash, and install into a virtual environment without contacting a package index:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --no-deps .\specself_local-0.3.3-py3-none-any.whl
.\.venv\Scripts\specself.exe init C:\path\to\new-kit
```

On macOS or Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-index --no-deps ./specself_local-0.3.3-py3-none-any.whl
.venv/bin/specself init /path/to/new-kit
```

## Platform support & confinement

`specself-local` supports **Windows (x64 and ARM64 on local NTFS and ReFS Dev
Drives)**, **Linux**, and **macOS** for `init`, `setup`, `doctor`, and `mcp`.

- **Fail-closed OS confinement:** Symlinks, Windows junctions, cloud reparse
  points (including OneDrive Files On-Demand placeholders), hardlinked files,
  network/UNC drives, case-sensitive Windows directories, and unsupported
  filesystems (such as FAT32/exFAT) are refused with actionable diagnostics and
  never followed.
- **Editor-friendly reads on Windows:** Ancestor directories always hold
  `FILE_SHARE_READ`-only handles (preventing directory rename, delete, or
  transient reparse substitution). Regular files prefer `FILE_SHARE_READ`, and
  when an editor already holds a write handle without delete access, the reader
  safely shares read/write while denying `FILE_SHARE_DELETE` and verifying two
  full bounded reads with SHA-256 content hashes plus pre/mid/post metadata
  checks. Any concurrent edit fails closed.
- **Safe `init`:** Uses exclusive handle creation (`NtCreateFile FILE_CREATE`
  on Windows; `openat` + `O_NOFOLLOW | O_EXCL` anchored on directory file
  descriptors on POSIX). Rollback removes only verified entries created by that
  invocation and never overwrites or deletes foreign files.

## Initialize a corpus

Choose an absent or empty directory whose parent already exists:

```bash
specself init /path/to/new-kit                  # flat layout (principles/, journal/, templates/)
specself init /path/to/new-kit --layout starter # specself-starter layout (your-life/..., templates/)
```

Initialization creates only empty directories and unchanged pinned starter
templates under `templates/`. It never authors principles or vision files.

For a first fictional example, save the following as
`principles/core/example.md`:

```markdown
---
title: Pause before a one-way decision
status: draft
kind: aspirational
domain: core
confidence: low
serves: []
created: 2026-10-10
last_reviewed: 2026-10-10
ended_on:
supersedes: []
---
# Pause before a one-way decision

Before a hard-to-reverse decision, write down one alternative.

## Why
Leave space to notice an overlooked option.

## Evidence
None. This is invented demonstration material, not a lived principle.

## Falsification
Reconsider if the pause repeatedly prevents necessary timely decisions.

## Tensions
Decisiveness and deliberation can conflict.
```

## `specself-starter` layout & policy manifest

Point `ROOT` directly at a [specself-starter](https://github.com/CaskeyCoding/specself-starter)
checkout or at `your-life/`:

- `--layout auto` (default) resolves either a flat root (`principles/`,
  `vision.md`, `goals/`, `areas/`, `projects/`, `habits/`, `journal/`) or
  `ROOT/your-life/` cleanly through confined handles.
- `--layout starter` strictly targets `ROOT/your-life/`; `--layout flat`
  strictly targets `ROOT`.
- Selectors prefixed with `your-life/` (such as `your-life/vision.md`) are also
  normalized automatically when consistent.

Instead of repeating `--allow` flags and manually bumping `--journal-since`,
define a confined JSON `--policy-file`:

```json
{
  "version": 1,
  "layout": "auto",
  "allow": [
    "vision.md",
    "principles/core/example.md",
    "goals/launch-v1.md",
    "areas/health.md",
    "projects/demo-page.md",
    "habits/weekly-review.md",
    "journal/2026-10-10.md"
  ],
  "journal_days": 14
}
```

Supported selectors are `vision.md`, `aspirational.md`,
`principles/<domain>/<slug>.md` (domains: `core`, `health`, `integrity`,
`learning`, `money`, `relationships`, `work`), `goals/<slug>.md`,
`areas/<slug>.md`, `projects/<slug>.md`, `habits/<slug>.md`, and
`journal/<slug>.md`. Journal selections require either `--journal-since
YYYY-MM-DD` or a rolling `--journal-days N` window (1 to 3650 days).

## Validate with `doctor`

```bash
specself doctor /path/to/new-kit --allow principles/core/example.md
specself doctor /path/to/specself-starter --policy-file /path/to/specself-policy.json
```

`doctor` performs no writes and emits JSON with `scope: "selected-files"`,
`valid`, `files_checked`, `snapshot_loaded_at`, `snapshot_file_count`,
`restart_hint`, `errors`, and `warnings`. Exit status is `0` for a
valid selection, `1` for invalid or unreadable selections, and `2` for CLI
usage errors.

- **Actionable, privacy-safe diagnostics:** Static schema field names, section
  headings, enum choices, and caller-selected relative paths are preserved
  (e.g., `principles/core/example.md: missing required field 'title'`), while
  all user values and private dates remain strictly `[redacted]`.
- **Partial-selection references:** Selecting a principle with
  `serves: [vision]` or a project with `serves: [goal:launch-v1]` without
  selecting the referenced file emits a structured warning instead of hard-failing
  the snapshot. Unselected files are never read to satisfy a reference.

## MCP over stdio

Configure your MCP client with the installed `specself` executable path (on
Windows, use `"C:/path/to/.venv/Scripts/specself.exe"`):

```json
{
  "command": "/path/to/.venv/bin/specself",
  "args": [
    "mcp", "/path/to/specself-starter",
    "--policy-file", "/path/to/specself-policy.json"
  ]
}
```

- **Fail-fast startup:** `specself mcp` validates the selected snapshot at
  launch and exits non-zero with redacted stderr diagnostics if the selection
  is invalid, instead of starting a broken session.
- **Zero-exposure launch:** `specself mcp ROOT` with no selections is valid and
  exposes zero corpus bytes.
- **Immutable snapshot & freshness status:** The selected files are loaded once
  into memory at server start. Call `get_snapshot_status()` to inspect
  `snapshot_loaded_at` (UTC ISO-8601), `snapshot_file_count`, and
  `restart_hint` (strictly zero filenames and zero note contents). Restart the
  MCP server to pick up edited notes. No tool can expand selection or mutate
  files.

### Read-only MCP tools

| Tool | Description |
|---|---|
| `get_principles()` | List selected principle metadata (`content_origin: "user-data"`) |
| `get_principle(id)` | Read one selected principle's Markdown and metadata |
| `get_vision()` | Read selected `vision.md` when available |
| `get_goals()` / `get_goal(id)` | List or read selected `goals/*.md` |
| `get_areas()` / `get_area(id)` | List or read selected `areas/*.md` |
| `get_projects()` / `get_project(id)` | List or read selected `projects/*.md` |
| `get_habits()` / `get_habit(id)` | List or read selected `habits/*.md` |
| `recent_journal(limit=10)` | Read selected journal entries within the date boundary (`1..20`) |
| `get_coherence(...)` | Advisory in-memory coherence summary (orphans, capacity, staleness, drift) over selected files |
| `get_snapshot_status()` | Snapshot load timestamp (UTC ISO-8601), loaded file count, and restart hint (zero filenames, zero note contents) |

MCP uses UTF-8 newline JSON and protocol version `2025-06-18`. `initialize`
returns `instructions` carrying the SpecSelf one rule; `tools/list` accepts the
optional `cursor` parameter and standard object-valued `params._meta`. Limits
are 100 selected files, 64 KiB per file, 2 MiB per snapshot, 128 KiB per
incoming line including LF, and 512 KiB per complete escaped outgoing envelope.

Legacy commands without an explicit root fail with migration guidance.
`SPECSELF_CORPUS_DIR`, AWS environment variables, and former S3 configuration
cannot select or authenticate a source.

## Maintainer verification

Run the full offline verification suite from a checkout:

```bash
python -m pytest -v
python scripts/release_check.py
```

The unchanged starter validator is pinned to source commit
`5b22bd90801c4964657d7453def715d19aa7fb7c`; its digest and source path are
recorded in `server/_vendor/provenance.json`. See `LICENSE`, `NOTICE`, and
`server/_vendor/LICENSE` for licensing.

Links: [specself.ai](https://specself.ai) · [specself-starter](https://github.com/CaskeyCoding/specself-starter) · [Glama](https://glama.ai/mcp/servers/CaskeyCoding/specself-local) · [mcptry](https://mcptry.com/servers/ai.specself/specself-local)
