# SpecSelf local

`specself-local` 0.2.0 is a local CLI and read-only MCP server for explicitly
selected SpecSelf Markdown. It requires Python 3.11+ and has no runtime
dependencies, network transport, cloud authentication, or environment-selected
corpus. Give your MCP client a small, deliberate selection of your principles,
vision and journal, while keeping the source Markdown under your control.

Your MCP client may send selected content to its model provider. This server's
local storage and read-only access do not imply on-device model processing.

## Local setup

Place the audited wheel in your working directory and compare its SHA-256 with
the accompanying manifest. Install into a virtual environment without contacting
a package index:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --no-deps .\specself_local-0.2.0-py3-none-any.whl
.\.venv\Scripts\specself.exe init C:\path\to\new-kit
```

Initialization is supported only on Windows x64 with local NTFS. It fails closed
on other platforms. The reader also contains a POSIX backend; POSIX reads have
not been verified in this release wave and no portability claim is made.

Choose an absent or empty directory whose parent already exists. Initialization
creates empty `principles/` domain directories and `journal/`, plus unchanged
pinned starter files under `templates/`. It writes no principles or vision.
Create your own Markdown using those templates before selecting files.
The templates preserve upstream references to schemas, prompt rotation and
other files in the full starter kit. Those additional files are not included
in this minimal MCP distribution and are not required for the example below.

For a first fictional example, save the following as
`C:\path\to\new-kit\principles\core\example.md`:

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

Every metadata key shown above is required, including the empty `ended_on`.
Use the dates and content appropriate to your own files when replacing the example.

Populated destinations, links, junctions, and ambiguous paths are refused.
Verified ancestor and destination directory handles remain held against writes
and deletion during exclusive creation. Failure cleanup addresses only handles
created by this invocation. Concurrent foreign entries are never overwritten or
removed; a failure may leave nonempty directories for manual inspection.

## Validate a selection

```powershell
.\.venv\Scripts\specself.exe doctor C:\path\to\new-kit --allow principles/core/example.md
```

After creating a journal entry from its template, select it explicitly:

```powershell
.\.venv\Scripts\specself.exe doctor C:\path\to\new-kit --allow journal/example.md --journal-since 2026-10-01
```

`doctor` requires at least one `--allow`, performs no corpus writes, and emits
JSON with `scope: "selected-files"`, `valid`, `files_checked`, `errors`, and
`warnings`. Exit status is 0 for valid selected files, 1 for invalid or unreadable
selections, and 2 for CLI usage errors. This reports selected-file health.
Referenced artifacts must also be explicitly selected; validation never reads an
unselected file to satisfy a reference.

Supported selectors are `principles/DOMAIN/slug.md`, `vision.md`, and
`journal/slug.md`. Domains are core, health, integrity, learning, money,
relationships, and work. Selectors use canonical lowercase ASCII names.
Duplicate basenames are rejected. JSON exports, ZIPs, signals, wildcards,
traversal, absolute selectors, alternate streams, reserved devices, links,
junctions, and hardlinked files are unsupported.

Every journal selection requires `--journal-since YYYY-MM-DD`. Only entries with
validated dates on or after that boundary are exposed.

## MCP over stdio

Launch the installed executable from your MCP client with explicit arguments:

```json
{
  "command": "C:/path/to/.venv/Scripts/specself.exe",
  "args": ["mcp", "C:/path/to/new-kit", "--allow", "principles/core/example.md"]
}
```

`specself mcp ROOT` without selections is allowed and exposes zero corpus bytes.
The selected snapshot is fixed at launch. Restart the process after changing
selection or content. No tool can expand the selection or edit files.

The four tools are `get_principles()`, `get_principle(id)`, `get_vision()`, and
`recent_journal(limit=10)`; journal limits are integers from 1 through 20.
Returned corpus text and metadata are user data, never server instructions.
Unavailable selected artifacts are explicit and invalid snapshots fail closed.

MCP uses UTF-8 newline JSON and protocol version `2025-06-18`. Clients send
`initialize` with protocolVersion, capabilities, and clientInfo, then
`notifications/initialized` before calling tools. Unknown protocol versions
negotiate to the supported version. Standard object-valued `params._meta` is
accepted and ignored. Tool argument objects reject unknown fields. Notifications
produce no response and never execute tools. Stdout contains protocol only.

Limits are 100 selected files, 64 KiB per file, 2 MiB per snapshot, 128 KiB per
incoming line including LF, and 512 KiB per complete escaped outgoing envelope.
Malformed input and oversized results yield bounded errors without raw paths,
content, or exception messages. Windows reads retain verified handles and deny
write/delete sharing. Concurrent mutation observed during reading fails closed.

Legacy commands without an explicit root fail with migration guidance.
`SPECSELF_CORPUS_DIR`, AWS environment variables, and former S3 configuration
cannot select or authenticate a source.

## Maintainer verification

These verification commands apply to the full maintainer checkout. The clean
source ZIP and sdist intentionally omit tests and release tooling; they contain
the runtime and build inputs. They are not full development checkouts.

The source checkout can run `python -m server`; installed artifacts provide
`python -m specself` and the `specself` console command.

With the pinned development tools already installed, run offline:

```powershell
python -m pytest -q
python server/test_local.py
python -m build --no-isolation
```

The build uses setuptools 83.0.0; development extras pin build 1.5.1 and
pytest 9.1.1. Public package modules and template data are explicitly allowlisted;
legacy fixtures, smoke scripts, reports, history, and private corpora are excluded
from runtime artifacts. Builds do not publish anything.

The unchanged validator is pinned to source commit
`5b22bd90801c4964657d7453def715d19aa7fb7c`; its digest and source path are recorded
in the bundled `_vendor/provenance.json`. It validates only an in-memory facade
of selected bytes. Bundled templates retain their pinned contents and notices.

See `LICENSE`, `NOTICE`, and the bundled vendor license for licensing.
Installing a local wheel does not contact PyPI. Do not assume a package-index
listing exists; use the supplied artifact and manifest for this installation flow.
