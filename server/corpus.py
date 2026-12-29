"""Explicit local selection, unchanged starter validation, read-only results."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import PurePosixPath
import re

try:
    from .confined import ConfinedError, read_confined_file, read_selected
    from .snapshot import SnapshotPath
    from ._vendor import kit_validate
except ImportError:  # Direct repository smoke invocation.
    from confined import ConfinedError, read_confined_file, read_selected
    from snapshot import SnapshotPath
    from _vendor import kit_validate

MAX_SELECTIONS = 100
MAX_FILE_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_JOURNAL_DAYS = 3650
_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]*\Z', re.ASCII)
_DECISION_SLUG = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]*\Z', re.ASCII)
_DEVICE = re.compile(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\Z')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')
_DATED_EVIDENCE_RE = re.compile(r'^-\s*([0-9]{4}-[0-9]{2}-[0-9]{2})\b')
_VALID_LAYOUTS = frozenset({'auto', 'flat', 'starter'})
_FLAT_HORIZONS = frozenset({'goals', 'areas', 'projects', 'habits', 'journal'})
_STARTER_PREFIX = 'your-life/'
_POLICY_KEYS = frozenset({'version', 'layout', 'allow', 'journal_since', 'journal_days'})
SNAPSHOT_RESTART_HINT = 'Snapshot loaded at server start; restart the MCP server to pick up edited notes.'

_KNOWN_FIELDS = frozenset().union(*kit_validate.REQUIRED_FIELDS.values()) | {
    'serves', 'supersedes', 'related',
}
_KNOWN_HEADINGS = frozenset(kit_validate.PRINCIPLE_SECTIONS) | {
    kit_validate.SUCCESS_CRITERIA_HEADING,
}
_KNOWN_STATUSES = frozenset().union(*kit_validate.STATUS_ENUMS.values())
_KNOWN_ATYPES = frozenset(kit_validate.REQUIRED_FIELDS.keys())
_EXTERNAL_REF_KINDS = frozenset({'goal', 'area', 'project', 'habit', 'principle', 'decision'})

_RE_MISSING_FIELD = re.compile(r"missing required field '([a-z_]+)'\Z")
_RE_MISSING_SECTION = re.compile(r"missing required section '([^']+)'\Z")
_RE_ENDED_TERMINAL = re.compile(r"ended_on empty while status '([a-z]+)' is terminal\Z")
_RE_ENDED_NONTERMINAL = re.compile(r"ended_on set while status '(.*)' is non-terminal\Z", re.DOTALL)
_RE_STATUS_ENUM = re.compile(r"status '.*' not in ([a-z]+) enum \(([a-z |]+)\)\Z", re.DOTALL)
_RE_FIELD_ENUM = re.compile(r"([a-z_]+) '.*' not in enum \(([a-z |]+)\)\Z", re.DOTALL)
_RE_BAD_DATE_FMT = re.compile(r"([a-z_]+) '.*' is not in YYYY-MM-DD format\Z", re.DOTALL)
_RE_BAD_DATE_CAL = re.compile(r"([a-z_]+) '.*' is not a real calendar date\Z", re.DOTALL)
_RE_UNRESOLVED_REF = re.compile(r"(serves|supersedes|related) ref '(.*)' does not resolve\Z", re.DOTALL)
_RE_STALE_WARN = re.compile(r"last_reviewed [0-9]{4}-[0-9]{2}-[0-9]{2} is more than ([0-9]+) days old\Z")


class CorpusError(ValueError):
    """A bounded, content-free local corpus error."""

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _date(value):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise CorpusError('A valid calendar date is required')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CorpusError('A valid calendar date is required') from None


def _validate_journal_days(value):
    if type(value) is not int or not 1 <= value <= MAX_JOURNAL_DAYS:
        raise CorpusError(f'journal_days must be an integer from 1 to {MAX_JOURNAL_DAYS}')
    return value


def _artifact_kind(selector):
    if selector == 'vision.md':
        return 'vision'
    if selector == 'aspirational.md':
        return 'aspirational'
    top = selector.split('/', 1)[0]
    return {
        'principles': 'principle',
        'goals': 'goal',
        'areas': 'area',
        'projects': 'project',
        'habits': 'habit',
        'journal': 'journal',
    }[top]


def _selector(value):
    if not isinstance(value, str) or len(value) > 240 or not value.endswith('.md'):
        raise CorpusError('Unsupported selection')
    parts = value.split('/')
    stem = parts[-1][:-3]
    if not _SLUG.fullmatch(stem) or _DEVICE.fullmatch(stem):
        raise CorpusError('Unsupported selection')
    if value in ('vision.md', 'aspirational.md'):
        return
    if len(parts) == 2 and parts[0] in _FLAT_HORIZONS:
        return
    if len(parts) == 3 and parts[0] == 'principles' and parts[1] in kit_validate.DOMAIN_ENUM:
        return
    raise CorpusError('Unsupported selection')


def _is_valid_external_ref(ref):
    if ref in kit_validate.SINGLETONS:
        return True
    if ':' not in ref:
        return False
    kind, slug = ref.split(':', 1)
    if kind not in _EXTERNAL_REF_KINDS or not 0 < len(slug) <= 120:
        return False
    if kind == 'decision':
        return bool(_DECISION_SLUG.fullmatch(slug))
    return bool(_SLUG.fullmatch(slug))


@dataclass(frozen=True)
class PolicyManifest:
    allow: tuple[str, ...]
    journal_since: str | None = None
    journal_days: int | None = None
    layout: str | None = None


def _decode_strict_json(raw: bytes):
    invalid = False

    def pairs(items):
        nonlocal invalid
        result = {}
        for key, value in items:
            if key in result:
                invalid = True
            result[key] = value
        return result

    def constant(_):
        nonlocal invalid
        invalid = True
        return None

    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            return constant(value)
        return parsed

    try:
        data = json.loads(
            raw.decode('utf-8'),
            object_pairs_hook=pairs,
            parse_constant=constant,
            parse_float=number,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise CorpusError('Policy file must be valid UTF-8 JSON') from None
    if invalid or type(data) is not dict:
        raise CorpusError('Policy file must be a JSON object without duplicate keys')
    return data


def load_policy_file(path) -> PolicyManifest:
    """Load and validate a confined JSON policy manifest."""
    raw_text = os.fspath(path)
    norm_parts = raw_text.replace('\\', '/').split('/')
    abs_parts = os.path.abspath(raw_text).replace('\\', '/').split('/')
    if any(part.lower() == '.sensitive' for part in (*norm_parts, *abs_parts)):
        raise CorpusError('Policy file path targets a restricted directory')
    try:
        raw = read_confined_file(path, MAX_FILE_BYTES)
    except ConfinedError as exc:
        raise CorpusError(f'Policy file could not be read safely: {exc}', hint=exc.hint) from None
    data = _decode_strict_json(raw)
    unknown = set(data) - _POLICY_KEYS
    if unknown:
        raise CorpusError('Policy file contains unsupported fields')
    if 'version' in data:
        if type(data['version']) is not int or data['version'] != 1:
            raise CorpusError('Policy file version must be 1')
    layout = data.get('layout')
    if layout is not None:
        if type(layout) is not str or layout not in _VALID_LAYOUTS:
            raise CorpusError('Policy file layout must be auto, flat, or starter')
    allow = data.get('allow', [])
    if type(allow) is not list or any(type(item) is not str for item in allow):
        raise CorpusError('Policy file allow must be a list of relative paths')
    journal_since = data.get('journal_since')
    if journal_since is not None:
        _date(journal_since)
    journal_days = data.get('journal_days')
    if journal_days is not None:
        _validate_journal_days(journal_days)
    if journal_since is not None and journal_days is not None:
        raise CorpusError('Policy file cannot set both journal_since and journal_days')
    return PolicyManifest(
        allow=tuple(allow),
        journal_since=journal_since,
        journal_days=journal_days,
        layout=layout,
    )


@dataclass(frozen=True, init=False)
class ExposurePolicy:
    paths: tuple[str, ...]
    journal_since: str | None
    journal_days: int | None
    starter_prefixed: bool

    def __init__(self, paths, journal_since=None, *, journal_days=None, today=None):
        if not isinstance(paths, (list, tuple)) or len(paths) > MAX_SELECTIONS:
            raise CorpusError('Selection limit exceeded or invalid selection')
        if any(not isinstance(path, str) for path in paths):
            raise CorpusError('Unsupported selection')
        prefixed = [path.startswith(_STARTER_PREFIX) for path in paths]
        if any(prefixed) and not all(prefixed):
            raise CorpusError('Cannot mix your-life/ prefixed and unprefixed selectors')
        starter_prefixed = bool(paths) and all(prefixed)
        normalized = [path[len(_STARTER_PREFIX):] if starter_prefixed else path for path in paths]
        for path in normalized:
            _selector(path)
        keys = [(_artifact_kind(path), PurePosixPath(path).stem) for path in normalized]
        if len(set(keys)) != len(keys):
            raise CorpusError('Duplicate selected identifiers')
        if journal_since is not None and journal_days is not None:
            raise CorpusError('Cannot combine journal_since and journal_days')
        effective_since = journal_since
        if effective_since is not None:
            _date(effective_since)
        if journal_days is not None:
            _validate_journal_days(journal_days)
            ref_today = today if isinstance(today, date) else date.today()
            effective_since = (ref_today - timedelta(days=journal_days)).isoformat()
        if any(path.startswith('journal/') for path in normalized) and effective_since is None:
            raise CorpusError('Journal selection requires an explicit date boundary')
        object.__setattr__(self, 'paths', tuple(normalized))
        object.__setattr__(self, 'journal_since', effective_since)
        object.__setattr__(self, 'journal_days', journal_days)
        object.__setattr__(self, 'starter_prefixed', starter_prefixed)


def _redact(diagnostic, allowed_paths=None):
    """Redact user values and dates while preserving static schema names and selected paths."""
    prefix = ''
    rest = diagnostic
    if ': ' in diagnostic:
        loc, candidate = diagnostic.split(': ', 1)
        rest = candidate
        if allowed_paths is not None and loc in allowed_paths:
            prefix = f'{loc}: '

    m = _RE_MISSING_FIELD.fullmatch(rest)
    if m and m.group(1) in _KNOWN_FIELDS:
        return (prefix + rest)[:500]
    m = _RE_MISSING_SECTION.fullmatch(rest)
    if m and m.group(1) in _KNOWN_HEADINGS:
        return (prefix + rest)[:500]
    if rest in (
        f"revealed principle has no dated item under '{kit_validate.EVIDENCE_HEADING}'",
        f"no checkbox under '{kit_validate.SUCCESS_CRITERIA_HEADING}'",
        'empty serves:',
    ):
        return (prefix + rest)[:500]
    m = _RE_ENDED_TERMINAL.fullmatch(rest)
    if m and m.group(1) in kit_validate.TERMINAL_STATUSES:
        return (prefix + rest)[:500]
    m = _RE_ENDED_NONTERMINAL.fullmatch(rest)
    if m:
        if m.group(1) in _KNOWN_STATUSES:
            return (prefix + rest)[:500]
        return (prefix + "ended_on set while status '[redacted]' is non-terminal")[:500]
    m = _RE_STATUS_ENUM.fullmatch(rest)
    if m and m.group(1) in _KNOWN_ATYPES:
        return (prefix + f"status '[redacted]' not in {m.group(1)} enum ({m.group(2)})")[:500]
    m = _RE_FIELD_ENUM.fullmatch(rest)
    if m and m.group(1) in _KNOWN_FIELDS:
        return (prefix + f"{m.group(1)} '[redacted]' not in enum ({m.group(2)})")[:500]
    m = _RE_BAD_DATE_FMT.fullmatch(rest)
    if m and m.group(1) in _KNOWN_FIELDS:
        return (prefix + f"{m.group(1)} '[redacted]' is not in YYYY-MM-DD format")[:500]
    m = _RE_BAD_DATE_CAL.fullmatch(rest)
    if m and m.group(1) in _KNOWN_FIELDS:
        return (prefix + f"{m.group(1)} '[redacted]' is not a real calendar date")[:500]
    m = _RE_UNRESOLVED_REF.fullmatch(rest)
    if m:
        return (prefix + f"{m.group(1)} ref '[redacted]' does not resolve")[:500]
    m = _RE_STALE_WARN.fullmatch(rest)
    if m:
        return (prefix + f"last_reviewed [redacted] is more than {m.group(1)} days old")[:500]

    # Fallback: greedy replacement also covers user values containing embedded quotes.
    message = re.sub(r"'.*'", "'[redacted]'", rest, flags=re.DOTALL)
    message = re.sub(r'\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b', '[redacted]', message)
    return (prefix + message)[:500]


def _read_with_layout(root, policy: ExposurePolicy, layout: str):
    if layout not in _VALID_LAYOUTS:
        raise CorpusError('Layout must be auto, flat, or starter')
    if policy.starter_prefixed and layout == 'flat':
        raise CorpusError('your-life/ selectors cannot be used with --layout flat')

    def read_starter():
        if not policy.paths:
            starter_root = os.path.join(os.fspath(root), 'your-life')
            read_selected(starter_root, [], MAX_FILE_BYTES, MAX_SNAPSHOT_BYTES)
            return {}
        disk_paths = [_STARTER_PREFIX + p for p in policy.paths]
        raw = read_selected(root, disk_paths, MAX_FILE_BYTES, MAX_SNAPSHOT_BYTES)
        return {name[len(_STARTER_PREFIX):]: data for name, data in raw.items()}

    if policy.starter_prefixed or layout == 'starter':
        return read_starter(), 'starter'
    if layout == 'flat':
        return read_selected(root, list(policy.paths), MAX_FILE_BYTES, MAX_SNAPSHOT_BYTES), 'flat'

    # layout == 'auto': try flat root first; fall back to your-life/ ONLY on not_found.
    try:
        return read_selected(root, list(policy.paths), MAX_FILE_BYTES, MAX_SNAPSHOT_BYTES), 'flat'
    except ConfinedError as first_error:
        if first_error.reason != 'not_found' or not policy.paths:
            raise
        try:
            return read_starter(), 'starter'
        except ConfinedError:
            raise first_error from None


class CorpusReader:
    """Immutable session snapshot; later launches pick up user edits."""

    def __init__(self, root, policy, *, layout='auto', today=None):
        if not isinstance(policy, ExposurePolicy):
            raise CorpusError('Explicit exposure policy required')
        self.policy = policy
        self._today = today if isinstance(today, date) else date.today()
        try:
            files, resolved_layout = _read_with_layout(root, policy, layout)
            self._texts = {name: data.decode('utf-8') for name, data in files.items()}
        except ConfinedError as exc:
            raise CorpusError(str(exc), hint=exc.hint) from None
        except (UnicodeError, OSError):
            raise CorpusError('Selected snapshot could not be read safely') from None
        self.resolved_layout = resolved_layout
        self.snapshot_loaded_at = (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace('+00:00', 'Z')
        )
        self.snapshot_file_count = len(self._texts)
        self._root = SnapshotPath(files)
        self._metadata = {}
        self._external_ref_warnings = []
        allowed_paths = frozenset(self._texts)
        try:
            raw_errors, raw_warnings, count = kit_validate.validate(self._root)
            self._metadata = {
                name: kit_validate.parse_frontmatter(text.lstrip('\ufeff'))[0]
                for name, text in self._texts.items()
            }
            errors = []
            warnings = [_redact(w, allowed_paths) for w in raw_warnings]
            for diag in raw_errors:
                if ': ' in diag:
                    loc, rest = diag.split(': ', 1)
                    match = _RE_UNRESOLVED_REF.fullmatch(rest)
                    if match and loc in allowed_paths and _is_valid_external_ref(match.group(2)):
                        note = f"{loc}: {match.group(1)} ref '[redacted]' targets an unselected artifact (not in snapshot)"
                        warnings.append(note)
                        self._external_ref_warnings.append(note)
                        continue
                errors.append(_redact(diag, allowed_paths))
            self._validation = {
                'scope': 'selected-files',
                'valid': not errors,
                'files_checked': count,
                'snapshot_loaded_at': self.snapshot_loaded_at,
                'snapshot_file_count': self.snapshot_file_count,
                'restart_hint': SNAPSHOT_RESTART_HINT,
                'errors': errors,
                'warnings': warnings,
            }
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
            self._validation = {
                'scope': 'selected-files',
                'valid': False,
                'files_checked': len(files),
                'snapshot_loaded_at': self.snapshot_loaded_at,
                'snapshot_file_count': self.snapshot_file_count,
                'restart_hint': SNAPSHOT_RESTART_HINT,
                'errors': ['Invalid artifact structure'],
                'warnings': [],
            }

    def validate_snapshot(self):
        return deepcopy(self._validation)

    def get_snapshot_status(self):
        """Return content-free, filename-free snapshot freshness metadata."""
        return {
            'snapshot_loaded_at': self.snapshot_loaded_at,
            'snapshot_file_count': self.snapshot_file_count,
            'restart_hint': SNAPSHOT_RESTART_HINT,
        }

    def _require_valid(self):
        if not self._validation['valid']:
            raise CorpusError('Selected snapshot failed validation; run doctor')

    def _artifact(self, path):
        return {
            'id': PurePosixPath(path).stem,
            'content_origin': 'user-data',
            'markdown': self._texts[path],
            'metadata': deepcopy(self._metadata[path]),
        }

    def _list_by_prefix(self, prefix):
        self._require_valid()
        return [
            {
                'id': PurePosixPath(path).stem,
                'content_origin': 'user-data',
                'metadata': deepcopy(self._metadata[path]),
            }
            for path in sorted(self._texts)
            if path.startswith(prefix)
        ]

    def _get_by_prefix(self, prefix, id, label):
        self._require_valid()
        if not isinstance(id, str) or len(id) > 240 or not _SLUG.fullmatch(id):
            raise CorpusError(f'Invalid {label} identifier')
        for path in self._texts:
            if path.startswith(prefix) and PurePosixPath(path).stem == id:
                return self._artifact(path)
        return None

    def list_principles(self):
        return self._list_by_prefix('principles/')

    def get_principle(self, id):
        return self._get_by_prefix('principles/', id, 'principle')

    def get_vision(self):
        self._require_valid()
        return self._artifact('vision.md') if 'vision.md' in self._texts else None

    def list_goals(self):
        return self._list_by_prefix('goals/')

    def get_goal(self, id):
        return self._get_by_prefix('goals/', id, 'goal')

    def list_areas(self):
        return self._list_by_prefix('areas/')

    def get_area(self, id):
        return self._get_by_prefix('areas/', id, 'area')

    def list_projects(self):
        return self._list_by_prefix('projects/')

    def get_project(self, id):
        return self._get_by_prefix('projects/', id, 'project')

    def list_habits(self):
        return self._list_by_prefix('habits/')

    def get_habit(self, id):
        return self._get_by_prefix('habits/', id, 'habit')

    def recent_journal(self, limit=10):
        self._require_valid()
        if type(limit) is not int or not 1 <= limit <= 20:
            raise CorpusError('Journal limit must be an integer from 1 to 20')
        if self.policy.journal_since is None:
            return []
        boundary = _date(self.policy.journal_since)
        paths = [
            path for path in self._texts if path.startswith('journal/')
            and _date(self._metadata[path].get('date')) >= boundary
        ]
        paths.sort(key=lambda path: (self._metadata[path]['date'], path), reverse=True)
        return [self._artifact(path) for path in paths[:limit]]

    def get_coherence(self, *, stale_days=90, stalled_days=7, project_ceiling=3, goal_ceiling=3):
        """Read-only, advisory coherence summary computed over the selected snapshot."""
        self._require_valid()
        for name, value, upper in (
            ('stale_days', stale_days, 3650),
            ('stalled_days', stalled_days, 3650),
            ('project_ceiling', project_ceiling, 100),
            ('goal_ceiling', goal_ceiling, 100),
        ):
            if type(value) is not int or not 1 <= value <= upper:
                raise CorpusError(f'{name} must be an integer from 1 to {upper}')

        today = self._today
        by_type = {k: [] for k in ('principle', 'goal', 'area', 'project', 'habit', 'journal', 'vision')}
        for path in sorted(self._texts):
            kind = _artifact_kind(path)
            if kind in by_type:
                by_type[kind].append((path, PurePosixPath(path).stem, self._metadata[path]))

        active_goal_ids = {
            slug for _, slug, meta in by_type['goal'] if meta.get('status') == 'active'
        }
        selected_goal_ids = {slug for _, slug, _ in by_type['goal']}
        selected_principle_ids = {slug for _, slug, _ in by_type['principle']}
        has_vision = bool(by_type['vision'])

        orphans = []
        for _, slug, meta in by_type['project']:
            if meta.get('status') != 'active':
                continue
            serves = meta.get('serves') if isinstance(meta.get('serves'), list) else []
            if not serves:
                orphans.append({'type': 'project', 'id': slug, 'reason': 'empty_serves',
                                'external_refs_unselected': False})
            else:
                goal_refs = [r.split(':', 1)[1] for r in serves if r.startswith('goal:')]
                if not any(g in active_goal_ids for g in goal_refs):
                    external = any(g not in selected_goal_ids for g in goal_refs)
                    orphans.append({
                        'type': 'project', 'id': slug,
                        'reason': 'unselected_goal_ref' if external else 'missing_active_goal_ref',
                        'external_refs_unselected': external,
                    })

        for _, slug, meta in by_type['goal']:
            if meta.get('status') != 'active':
                continue
            serves = meta.get('serves') if isinstance(meta.get('serves'), list) else []
            if not serves:
                orphans.append({'type': 'goal', 'id': slug, 'reason': 'empty_serves',
                                'external_refs_unselected': False})
            else:
                has_selected_upward = (
                    ('vision' in serves and has_vision)
                    or any(
                        r.startswith('principle:') and r.split(':', 1)[1] in selected_principle_ids
                        for r in serves
                    )
                )
                if not has_selected_upward:
                    has_external_upward = (
                        ('vision' in serves and not has_vision)
                        or any(
                            r.startswith('principle:') and r.split(':', 1)[1] not in selected_principle_ids
                            for r in serves
                        )
                    )
                    orphans.append({
                        'type': 'goal', 'id': slug,
                        'reason': 'unselected_upward_ref' if has_external_upward else 'missing_vision_or_principle_ref',
                        'external_refs_unselected': has_external_upward,
                    })

        for _, slug, meta in by_type['habit']:
            if meta.get('status') != 'active':
                continue
            serves = meta.get('serves') if isinstance(meta.get('serves'), list) else []
            if not serves:
                orphans.append({'type': 'habit', 'id': slug, 'reason': 'empty_serves',
                                'external_refs_unselected': False})

        stalled_projects = []
        active_projects = 0
        for _, slug, meta in by_type['project']:
            if meta.get('status') != 'active':
                continue
            active_projects += 1
            last_moved = meta.get('last_moved')
            if last_moved:
                try:
                    days = (today - _date(last_moved)).days
                    if days > stalled_days:
                        stalled_projects.append({
                            'id': slug, 'last_moved': last_moved, 'days_since_moved': days,
                        })
                except CorpusError:
                    pass

        stale = []
        for kind in ('principle', 'goal', 'area', 'project', 'habit'):
            for _, slug, meta in by_type[kind]:
                if meta.get('status') in kit_validate.TERMINAL_STATUSES:
                    continue
                last_reviewed = meta.get('last_reviewed')
                if last_reviewed:
                    try:
                        days = (today - _date(last_reviewed)).days
                        if days > stale_days:
                            stale.append({
                                'type': kind, 'id': slug,
                                'last_reviewed': last_reviewed, 'days_stale': days,
                            })
                    except CorpusError:
                        pass

        revealed_drift = []
        for path, slug, meta in by_type['principle']:
            if meta.get('status') != 'active' or meta.get('kind') != 'revealed':
                continue
            _, body = kit_validate.parse_frontmatter(self._texts[path].lstrip('\ufeff'))
            section = kit_validate.extract_section(body, kit_validate.EVIDENCE_HEADING) or []
            dates = []
            for line in section:
                match = _DATED_EVIDENCE_RE.match(line.strip())
                if match:
                    try:
                        dates.append(_date(match.group(1)))
                    except CorpusError:
                        pass
            latest = max(dates) if dates else None
            if latest is None or (today - latest).days > stale_days:
                revealed_drift.append({
                    'id': slug,
                    'latest_evidence': latest.isoformat() if latest is not None else None,
                })

        return {
            'content_origin': 'user-data',
            'scope': 'selected-files',
            'as_of': today.isoformat(),
            'advisory_only': True,
            'counts': {
                'principles': len(by_type['principle']),
                'vision': len(by_type['vision']),
                'goals': len(by_type['goal']),
                'areas': len(by_type['area']),
                'projects': len(by_type['project']),
                'habits': len(by_type['habit']),
                'journal': len(by_type['journal']),
            },
            'orphans': orphans,
            'capacity': {
                'active_projects': active_projects,
                'stalled_projects': stalled_projects,
                'project_ceiling': project_ceiling,
                'over_project_ceiling': active_projects > project_ceiling,
                'active_goals': len(active_goal_ids),
                'goal_ceiling': goal_ceiling,
                'over_goal_ceiling': len(active_goal_ids) > goal_ceiling,
            },
            'stale': stale,
            'revealed_drift': revealed_drift,
            'contradiction_check': 'deferred_to_human_session',
            'external_ref_warnings': list(self._external_ref_warnings),
        }
