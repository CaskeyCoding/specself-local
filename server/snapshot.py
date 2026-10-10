"""Read-only Path facade over selected bytes; never touches the filesystem."""
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from types import MappingProxyType


def _matches(parts, pattern):
    if len(pattern) > 64:
        raise ValueError('Reference pattern exceeds validation budget')
    positions = {0}
    for component in pattern:
        if not positions:
            return False
        if component == '**':
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions
                         if index < len(parts) and fnmatchcase(parts[index], component)}
    return len(parts) in positions


class SnapshotPath:
    def __init__(self, files, rel=''):
        self._files = MappingProxyType(dict(files))
        self._rel = PurePosixPath(rel)

    def __str__(self):
        return str(self._rel)

    def __lt__(self, other):
        return str(self) < str(other)

    def __truediv__(self, part):
        return SnapshotPath(self._files, self._rel / part)

    @property
    def parts(self):
        return self._rel.parts

    @property
    def name(self):
        return self._rel.name

    def relative_to(self, other):
        return self._rel.relative_to(other._rel)

    def is_file(self):
        return str(self) in self._files

    def is_dir(self):
        prefix = '' if str(self) == '.' else str(self) + '/'
        return str(self) == '.' or any(name.startswith(prefix) for name in self._files)

    def read_text(self, encoding='utf-8'):
        try:
            return self._files[str(self)].decode(encoding)
        except KeyError:
            raise FileNotFoundError('Unselected artifact') from None

    def glob(self, pattern):
        for name in sorted(self._files):
            path = PurePosixPath(name)
            try:
                rel = path.relative_to(self._rel)
            except ValueError:
                continue
            if _matches(rel.parts, PurePosixPath(pattern).parts):
                yield SnapshotPath(self._files, name)

    def rglob(self, pattern):
        yield from self.glob('**/' + pattern)
