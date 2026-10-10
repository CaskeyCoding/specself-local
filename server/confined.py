"""Bounded selected-file snapshots through held, inspected OS handles.

No directory discovery or resolve-then-open: Windows pins every ancestor from
the drive root; POSIX traverses from / through O_NOFOLLOW directory descriptors.
All files stay open until the entire snapshot has been checked. POSIX cannot
lock out arbitrary writers; metadata and repeated content checks detect changes
observed during the snapshot, rather than promising an atomic filesystem snapshot.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import ctypes
import ntpath
import os
from pathlib import Path
import platform
import re
import stat
import sys


class ConfinedError(Exception):
    """A bounded, generic error safe to return without filesystem details."""

    def __init__(self):
        super().__init__("Selected snapshot could not be read safely.")


@dataclass(frozen=True)
class _State:
    identity: tuple
    size: int
    changed: tuple


def _reject():
    raise ConfinedError() from None


def _platform():
    if os.name == "nt" and sys.platform == "win32":
        if ctypes.sizeof(ctypes.c_void_p) == 8 and platform.machine().lower() in {"amd64", "x86_64"}:
            return "windows"
    elif os.name == "posix":
        return "posix"
    return "unsupported"


_RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$"} | {
    f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10)
}
_COMPONENT = re.compile(r"[a-z0-9][a-z0-9_.-]*", re.ASCII)


def _selectors(paths):
    if type(paths) is not list or len(paths) > 100:
        _reject()
    selected = []
    for path in paths:
        if type(path) is not str or not 0 < len(path) <= 1024:
            _reject()
        parts = path.split("/")
        if len(parts) > 64 or any(
            not _COMPONENT.fullmatch(part) or part.endswith(".")
            or part.split(".")[0] in _RESERVED or len(part) > 255
            for part in parts
        ):
            _reject()
        selected.append(path)
    if len(set(selected)) != len(selected):
        _reject()
    return selected


def _root_text(root):
    if not isinstance(root, (str, Path)):
        _reject()
    root = os.fspath(root)
    if not root or "\x00" in root or len(root) > 32760:
        _reject()
    return root


def _bounded_read(reader, handle, size):
    # One extra byte detects growth even when a filesystem delays timestamps.
    pieces = []
    count = 0
    while True:
        piece = reader.read(handle, min(65536, size - count + 1))
        if not piece:
            break
        count += len(piece)
        if count > size:
            _reject()
        pieces.append(piece)
    if count != size:
        _reject()
    return b"".join(pieces)


def _snapshot(reader, root, selected, max_file_bytes, max_total_bytes):
    reader.prepare(root)
    files = []
    total = 0
    # Acquire every file before reading any bytes; retain all handles, including
    # earlier files, through the final snapshot-wide validation.
    for selector in selected:
        handle, location = reader.open_file(selector)
        initial = reader.state(handle, location)
        if initial.size < 0 or initial.size > max_file_bytes:
            _reject()
        total += initial.size
        if total > max_total_bytes:
            _reject()
        files.append((selector, handle, location, initial))
    result = {
        selector: _bounded_read(reader, handle, initial.size)
        for selector, handle, _, initial in files
    }
    reader.check_dirs()
    for selector, handle, location, initial in files:
        if reader.state(handle, location) != initial:
            _reject()
        reader.rewind(handle)
        if _bounded_read(reader, handle, initial.size) != result[selector]:
            _reject()
    reader.check_dirs()
    for _, handle, location, initial in files:
        if reader.state(handle, location) != initial:
            _reject()
    return result


def read_selected(
    root: str | Path, paths: list[str], max_file_bytes=65536, max_total_bytes=2097152
) -> dict[str, bytes]:
    """Read only selected files or fail the complete snapshot with ConfinedError.

    Limits are nonnegative integers (zero permits empty files). Selectors are
    additionally checked here even though the caller owns canonical kit policy.
    Root paths are lexical: links in *any* ancestor are rejected, never resolved.
    """
    try:
        selected = _selectors(paths)
        root = _root_text(root)
        if any(type(limit) is not int or limit < 0 for limit in (max_file_bytes, max_total_bytes)):
            _reject()
        backend = _platform()
        with ExitStack() as handles:
            if backend == "windows":
                reader = _Windows(handles)
            elif backend == "posix":
                reader = _Posix(handles)
            else:
                _reject()
            return _snapshot(reader, root, selected, max_file_bytes, max_total_bytes)
    except (ConfinedError, OSError, ValueError, OverflowError, TypeError, NotImplementedError):
        # Do not retain the raw OS exception as a visible chained traceback.
        raise ConfinedError() from None


class _Posix:
    def __init__(self, handles):
        if (os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
                or os.stat not in os.supports_follow_symlinks
                or any(not hasattr(os, flag) for flag in
                       ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_CLOEXEC"))):
            _reject()
        self.handles = handles
        self.dirs = {}
        self.edges = []
        self.dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def _hold(self, fd):
        self.handles.callback(os.close, fd)
        return fd

    @staticmethod
    def _identity(info):
        return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)

    def _dir(self, parent, name):
        fd = self._hold(os.open(name, self.dir_flags, dir_fd=parent))
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            _reject()
        identity = self._identity(info)
        if self._identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity:
            _reject()
        self.edges.append((parent, name, fd, identity))
        return fd

    def prepare(self, root):
        if ".." in root.split("/") or root.startswith("//"):
            _reject()
        absolute = os.path.abspath(root)
        components = [part for part in absolute.split("/") if part]
        if len(components) > 256:
            _reject()
        parent = self._dir(None, "/")
        for name in components:
            parent = self._dir(parent, name)
        self.dirs[()] = parent

    def open_file(self, selector):
        parts = selector.split("/")
        key = ()
        parent = self.dirs[key]
        for name in parts[:-1]:
            key += (name,)
            if key not in self.dirs:
                self.dirs[key] = self._dir(parent, name)
            parent = self.dirs[key]
        fd = self._hold(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                dir_fd=parent))
        return fd, (parent, parts[-1])

    def state(self, fd, location):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            _reject()
        parent, name = location
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if self._identity(named) != self._identity(info) or named.st_nlink != 1:
            _reject()
        return _State(self._identity(info), info.st_size, (info.st_mtime_ns, info.st_ctime_ns))

    def check_dirs(self):
        for parent, name, fd, identity in self.edges:
            if (self._identity(os.fstat(fd)) != identity
                    or self._identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity):
                _reject()

    def read(self, fd, count):
        return os.read(fd, count)

    def rewind(self, fd):
        os.lseek(fd, 0, os.SEEK_SET)


class _Windows:
    """Win64 ABI. Absolute descendant opens are pinned by held parent handles."""

    def __init__(self, handles):
        from ctypes import wintypes as w

        class FileInfo(ctypes.Structure):
            _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME),
                        ("accessed", w.FILETIME), ("written", w.FILETIME),
                        ("volume", w.DWORD), ("size_high", w.DWORD), ("size_low", w.DWORD),
                        ("links", w.DWORD), ("index_high", w.DWORD), ("index_low", w.DWORD)]

        class BasicInfo(ctypes.Structure):
            _fields_ = [("created", ctypes.c_longlong), ("accessed", ctypes.c_longlong),
                        ("written", ctypes.c_longlong), ("changed", ctypes.c_longlong),
                        ("attributes", w.DWORD)]

        class StandardInfo(ctypes.Structure):
            _fields_ = [("allocation", ctypes.c_longlong), ("size", ctypes.c_longlong),
                        ("links", w.DWORD), ("delete_pending", ctypes.c_ubyte),
                        ("directory", ctypes.c_ubyte)]

        self.FileInfo, self.BasicInfo, self.StandardInfo = FileInfo, BasicInfo, StandardInfo
        self.handles, self.dirs, self.volume = handles, {}, None
        dll = ctypes.WinDLL("kernel32", use_last_error=True)

        def bind(name, args, result):
            function = getattr(dll, name)
            function.argtypes, function.restype = args, result
            return function

        self.create = bind("CreateFileW", [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                                          w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        self.close = bind("CloseHandle", [w.HANDLE], w.BOOL)
        self.info = bind("GetFileInformationByHandle", [w.HANDLE, ctypes.POINTER(FileInfo)], w.BOOL)
        self.extra = bind("GetFileInformationByHandleEx", [w.HANDLE, ctypes.c_int,
                                                          ctypes.c_void_p, w.DWORD], w.BOOL)
        self.final = bind("GetFinalPathNameByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD)
        self.compare_name = bind("CompareStringOrdinal", [w.LPCWSTR, ctypes.c_int,
                                                          w.LPCWSTR, ctypes.c_int, w.BOOL], ctypes.c_int)
        self.file_type = bind("GetFileType", [w.HANDLE], w.DWORD)
        self.drive_type = bind("GetDriveTypeW", [w.LPCWSTR], w.UINT)
        self.volume_info = bind("GetVolumeInformationByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD,
                                ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD),
                                ctypes.POINTER(w.DWORD), w.LPWSTR, w.DWORD], w.BOOL)
        self.read_file = bind("ReadFile", [w.HANDLE, ctypes.c_void_p, w.DWORD,
                                           ctypes.POINTER(w.DWORD), ctypes.c_void_p], w.BOOL)
        self.seek = bind("SetFilePointerEx", [w.HANDLE, ctypes.c_longlong,
                                              ctypes.POINTER(ctypes.c_longlong), w.DWORD], w.BOOL)

    def _open(self, path, directory):
        # Share only reads for BOTH directories and files. Directory write
        # handles permit transient FSCTL_SET_REPARSE_POINT / restore attacks,
        # which final metadata checks alone cannot exclude. This also rejects
        # incompatible handles that predate this snapshot. FILE_LIST_DIRECTORY
        # is essential: attribute-only opens do NOT participate in sharing
        # enforcement, even with share=READ. No directory listing is performed.
        handle = self.create("\\\\?\\" + path, 0x81 if directory else 0x80000000,
                             1, None, 3, 0x02000000 | 0x00200000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            _reject()
        self.handles.callback(self.close, handle)
        return handle

    def _final_path(self, handle):
        buffer = ctypes.create_unicode_buffer(32768)
        length = self.final(handle, buffer, len(buffer), 0)  # normalized DOS volume path
        if not 0 < length < len(buffer) or not buffer.value.startswith("\\\\?\\"):
            _reject()
        drive, tail = ntpath.splitdrive(buffer.value[4:])
        if not re.fullmatch(r"[a-zA-Z]:", drive) or not tail.startswith("\\"):
            _reject()
        # Drive letters cannot distinguish siblings; every other component can.
        return drive.upper() + tail

    def _inspect(self, handle, path, directory):
        if self.file_type(handle) != 1:  # FILE_TYPE_DISK
            _reject()
        info, basic, standard = self.FileInfo(), self.BasicInfo(), self.StandardInfo()
        if (not self.info(handle, ctypes.byref(info))
                or not self.extra(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic))
                or not self.extra(handle, 1, ctypes.byref(standard), ctypes.sizeof(standard))):
            _reject()
        if (info.attributes & 0x400 or basic.attributes & 0x400  # REPARSE_POINT
                or bool(info.attributes & 0x10) != directory
                or bool(basic.attributes & 0x10) != directory
                or bool(standard.directory) != directory or standard.delete_pending
                or (self.volume is not None and info.volume != self.volume)):
            _reject()
        if not directory and (info.links != 1 or standard.links != 1):
            _reject()
        if directory:
            # FILE_CASE_SENSITIVE_INFO. Unknown support/flags also fail closed.
            # Check every ancestor, not just the selected root or file parent.
            flags = ctypes.c_uint32()
            if not self.extra(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)) or flags.value:
                _reject()
        # Root spelling comes from held verified handles. Selected components
        # must match exactly, even on ordinary case-insensitive NTFS directories.
        if self._final_path(handle).rstrip("\\") != path.rstrip("\\"):
            _reject()
        size = (info.size_high << 32) | info.size_low
        if not directory and size != standard.size:
            _reject()
        return _State((info.volume, info.index_high, info.index_low, directory), size,
                      (basic.created, basic.written, basic.changed, basic.attributes))

    def open_dir(self, path):
        handle = self._open(path, True)
        initial = self._inspect(handle, path, True)
        self.dirs[path] = (handle, initial.identity)
        return handle

    def _open_root_dir(self, path):
        handle = self._open(path, True)
        actual = self._final_path(handle)
        if ntpath.basename(path):
            # The parent is already pinned, verified case-insensitive, and named
            # canonically. Only the human-supplied root component may differ in
            # case; accept no different parent, short-name alias, or substitution.
            if (ntpath.dirname(actual) != ntpath.dirname(path)
                    or self.compare_name(ntpath.basename(actual), -1,
                                         ntpath.basename(path), -1, True) != 2):
                _reject()
        elif actual != path:
            _reject()
        initial = self._inspect(handle, actual, True)
        self.dirs[actual] = (handle, initial.identity)
        return handle, actual

    def prepare(self, root):
        root = root.replace("/", "\\")
        drive, tail = ntpath.splitdrive(root)
        if root.startswith("\\\\") or (drive and not tail.startswith("\\")):
            _reject()
        # Reject aliases before abspath can collapse them or Win32 can map devices.
        for part in tail.split("\\"):
            if part and part != "." and (part == ".." or part.endswith((".", " "))
                    or ":" in part or part.split(".")[0].lower() in _RESERVED):
                _reject()
        absolute = ntpath.abspath(root)
        drive, tail = ntpath.splitdrive(absolute)
        if not re.fullmatch(r"[a-zA-Z]:", drive) or not tail.startswith("\\"):
            _reject()
        components = [part for part in tail.split("\\") if part]
        if len(components) > 256:
            _reject()
        current = drive.upper() + "\\"
        if self.drive_type(current) != 3:  # local, fixed disk only; no UNC/mapped shares
            _reject()
        handle, current = self._open_root_dir(current)
        filesystem = ctypes.create_unicode_buffer(32)
        if not self.volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)):
            _reject()
        if filesystem.value != "NTFS":
            _reject()
        self.volume = self.dirs[current][1][0]
        for part in components:
            _, current = self._open_root_dir(ntpath.join(current, part))
        self.root = current

    def open_file(self, selector):
        parts = selector.split("/")
        parent = self.root
        for part in parts[:-1]:
            parent = ntpath.join(parent, part)
            if parent not in self.dirs:
                self.open_dir(parent)
        path = ntpath.join(parent, parts[-1])
        return self._open(path, False), path

    def state(self, handle, location):
        return self._inspect(handle, location, False)

    def check_dirs(self):
        for path, (handle, identity) in self.dirs.items():
            if self._inspect(handle, path, True).identity != identity:
                _reject()

    def read(self, handle, count):
        buffer = ctypes.create_string_buffer(count)
        read = ctypes.c_ulong()
        if not self.read_file(handle, buffer, count, ctypes.byref(read), None):
            _reject()
        return buffer.raw[:read.value]

    def rewind(self, handle):
        if not self.seek(handle, 0, None, 0):
            _reject()
