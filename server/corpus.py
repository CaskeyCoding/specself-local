"""Explicit local selection, unchanged starter validation, read-only results."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath
import re

try:
    from .confined import ConfinedError, read_selected
    from .snapshot import SnapshotPath
    from ._vendor import kit_validate
except ImportError:  # Direct repository smoke invocation.
    from confined import ConfinedError, read_selected
    from snapshot import SnapshotPath
    from _vendor import kit_validate

MAX_SELECTIONS = 100
MAX_FILE_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_SLUG = re.compile(r'[a-z0-9][a-z0-9_-]*\Z', re.ASCII)
_DEVICE = re.compile(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\Z')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\Z')


class CorpusError(ValueError):
    """A bounded, content-free local corpus error."""


def _date(value):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise CorpusError('A valid calendar date is required')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CorpusError('A valid calendar date is required') from None


def _selector(value):
    if not isinstance(value, str) or len(value) > 240 or not value.endswith('.md'):
        raise CorpusError('Unsupported selection')
    parts = value.split('/')
    stem = parts[-1][:-3]
    if not _SLUG.fullmatch(stem) or _DEVICE.fullmatch(stem):
        raise CorpusError('Unsupported selection')
    if value == 'vision.md':
        return
    if len(parts) == 2 and parts[0] == 'journal':
        return
    if len(parts) == 3 and parts[0] == 'principles' and parts[1] in kit_validate.DOMAIN_ENUM:
        return
    raise CorpusError('Unsupported selection')


@dataclass(frozen=True, init=False)
class ExposurePolicy:
    paths: tuple[str, ...]
    journal_since: str | None

    def __init__(self, paths, journal_since=None):
        if not isinstance(paths, (list, tuple)) or len(paths) > MAX_SELECTIONS:
            raise CorpusError('Selection limit exceeded or invalid selection')
        for path in paths:
            _selector(path)
        ids = [PurePosixPath(path).stem for path in paths]
        if len(set(ids)) != len(ids):
            raise CorpusError('Duplicate selected identifiers')
        if journal_since is not None:
            _date(journal_since)
        if any(path.startswith('journal/') for path in paths) and journal_since is None:
            raise CorpusError('Journal selection requires an explicit date boundary')
        object.__setattr__(self, 'paths', tuple(paths))
        object.__setattr__(self, 'journal_since', journal_since)


def _redact(diagnostic):
    # Greedy replacement also covers user values containing embedded quotes.
    message = diagnostic.split(': ', 1)[-1]
    message = re.sub(r"'.*'", "'[redacted]'", message, flags=re.DOTALL)
    return re.sub(r'\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b', '[redacted]', message)[:500]


class CorpusReader:
    """Immutable session snapshot; later launches pick up user edits."""
    def __init__(self, root, policy):
        if not isinstance(policy, ExposurePolicy):
            raise CorpusError('Explicit exposure policy required')
        self.policy = policy
        try:
            files = read_selected(root, list(policy.paths), MAX_FILE_BYTES, MAX_SNAPSHOT_BYTES)
            self._texts = {name: data.decode('utf-8') for name, data in files.items()}
        except (ConfinedError, UnicodeError, OSError):
            raise CorpusError('Selected snapshot could not be read safely') from None
        self._root = SnapshotPath(files)
        self._metadata = {}
        try:
            errors, warnings, count = kit_validate.validate(self._root)
            self._metadata = {
                name: kit_validate.parse_frontmatter(text.lstrip('\ufeff'))[0]
                for name, text in self._texts.items()
            }
            self._validation = {
                'scope': 'selected-files', 'valid': not errors, 'files_checked': count,
                'errors': [_redact(e) for e in errors],
                'warnings': [_redact(w) for w in warnings],
            }
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
            self._validation = {
                'scope': 'selected-files', 'valid': False, 'files_checked': len(files),
                'errors': ['Invalid artifact structure'], 'warnings': [],
            }

    def validate_snapshot(self):
        return deepcopy(self._validation)

    def _require_valid(self):
        if not self._validation['valid']:
            raise CorpusError('Selected snapshot failed validation; run doctor')

    def _artifact(self, path):
        return {
            'id': PurePosixPath(path).stem, 'content_origin': 'user-data',
            'markdown': self._texts[path], 'metadata': deepcopy(self._metadata[path]),
        }

    def list_principles(self):
        self._require_valid()
        return [
            {'id': PurePosixPath(path).stem, 'content_origin': 'user-data',
             'metadata': deepcopy(self._metadata[path])}
            for path in sorted(self._texts) if path.startswith('principles/')
        ]

    def get_principle(self, id):
        self._require_valid()
        if not isinstance(id, str) or len(id) > 240 or not _SLUG.fullmatch(id):
            raise CorpusError('Invalid principle identifier')
        for path in self._texts:
            if path.startswith('principles/') and PurePosixPath(path).stem == id:
                return self._artifact(path)
        return None

    def get_vision(self):
        self._require_valid()
        return self._artifact('vision.md') if 'vision.md' in self._texts else None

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
