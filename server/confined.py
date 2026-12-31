"""Bounded selected-file snapshots through held, inspected OS handles.

No directory discovery or resolve-then-open: Windows pins every ancestor from
the drive root; POSIX traverses from / through O_NOFOLLOW directory descriptors.
All files stay open until the entire snapshot has been checked.

Security invariants preserved under Windows editor read-sharing:
- Every ancestor directory from the drive root to each file parent is opened
  with FILE_SHARE_READ only (denying both write and delete sharing), which
  prevents directory rename, deletion, and transient FSCTL_SET_REPARSE_POINT
  substitution attacks.
- Regular files are first opened with FILE_SHARE_READ only. Only when an
  existing program (such as an editor) already holds a write handle without
  delete access (ERROR_SHARING_VIOLATION) does the reader retry with
  FILE_SHARE_READ | FILE_SHARE_WRITE, still denying FILE_SHARE_DELETE so
  rename, unlink, and replacement remain blocked.
- Every snapshot performs two complete bounded reads with SHA-256 content-hash
  verification plus pre-, mid-, and post-read handle metadata and directory-pin
  checks; any concurrent mutation observed during the snapshot fails closed.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import ctypes
import errno
import hashlib
import ntpath
import os
from pathlib import Path
import re
import stat
import sys

_REASON_MESSAGES = {
    "generic": "Selected snapshot could not be read safely.",
    "not_found": "Selected snapshot could not be read safely.",
    "reparse_point": "Selected path crosses a symlink, junction, or cloud reparse point.",
    "unsupported_filesystem": "Selected volume filesystem is unsupported (local NTFS or ReFS required).",
    "remote_volume": "Network or non-fixed drives are unsupported; use a local fixed volume.",
    "sharing_violation": "Selected file or directory is locked by another program.",
    "case_sensitive_dir": "Case-sensitive directories are unsupported.",
    "hardlink": "Hardlinked files are unsupported; use a single-link regular file.",
    "concurrent_mutation": "Selected snapshot changed while being read; retry after edits settle.",
    "unsupported_platform": "This platform is unsupported for confined reads.",
}

_REASON_HINTS = {
    "reparse_point": (
        "Move or mirror your corpus to a local non-junctioned folder; symlinks, "
        "junctions, and OneDrive Files On-Demand cloud placeholders are refused."
    ),
    "unsupported_filesystem": (
        "Place your corpus on a local NTFS or ReFS volume (FAT32, exFAT, and "
        "virtual filesystems are refused)."
    ),
    "remote_volume": "Copy your corpus onto a local fixed drive rather than a UNC or mapped network share.",
    "sharing_violation": (
        "Close any program holding an exclusive or delete lock on the corpus "
        "folder or selected file and retry."
    ),
    "case_sensitive_dir": "Disable Windows per-directory case sensitivity on the corpus path and its ancestors.",
    "hardlink": "Replace hardlinked files with independent single-link regular files.",
    "concurrent_mutation": "Save pending edits and retry once the file is quiescent.",
}

# Reparse points and Windows cloud-placeholder attributes (OneDrive Files On-Demand).
_WINDOWS_REPARSE_OR_CLOUD = 0x400 | 0x1000 | 0x40000 | 0x400000
_WINDOWS_ALLOWED_FS = frozenset({"NTFS", "ReFS"})
# ReFS does not support WSL per-directory case sensitivity queries.
_REFS_CS_UNSUPPORTED_ERRORS = frozenset({1, 50, 87})


class ConfinedError(Exception):
    """A bounded, generic error safe to return without filesystem details."""

    def __init__(self, reason: str = "generic"):
        if reason not in _REASON_MESSAGES:
            reason = "generic"
        self.reason = reason
        self.hint = _REASON_HINTS.get(reason)
        super().__init__(_REASON_MESSAGES[reason])


@dataclass(frozen=True)
class _State:
    identity: tuple
    size: int
    changed: tuple


def _reject(reason: str = "generic"):
    raise ConfinedError(reason) from None


# Win32 SYSTEM_INFO.wProcessorArchitecture values supported by _Windows (Win64 ABI).
_WINDOWS_NATIVE_ARCHS = {
    9: "amd64",   # PROCESSOR_ARCHITECTURE_AMD64
    12: "arm64",  # PROCESSOR_ARCHITECTURE_ARM64
}


class _SystemInfoStruct(ctypes.Structure):
    _fields_ = [
        ("wProcessorArchitecture", ctypes.c_ushort),
        ("wReserved", ctypes.c_ushort),
    ]


class _SystemInfoUnion(ctypes.Union):
    _anonymous_ = ("_struct",)
    _fields_ = [
        ("dwOemId", ctypes.c_uint32),
        ("_struct", _SystemInfoStruct),
    ]


class _SystemInfo(ctypes.Structure):
    """Win32 SYSTEM_INFO structure for kernel32!GetNativeSystemInfo."""

    _anonymous_ = ("_u",)
    _fields_ = [
        ("_u", _SystemInfoUnion),
        ("dwPageSize", ctypes.c_uint32),
        ("lpMinimumApplicationAddress", ctypes.c_void_p),
        ("lpMaximumApplicationAddress", ctypes.c_void_p),
        ("dwActiveProcessorMask", ctypes.c_size_t),
        ("dwNumberOfProcessors", ctypes.c_uint32),
        ("dwProcessorType", ctypes.c_uint32),
        ("dwAllocationGranularity", ctypes.c_uint32),
        ("wProcessorLevel", ctypes.c_ushort),
        ("wProcessorRevision", ctypes.c_ushort),
    ]


def _windows_native_arch() -> str | None:
    """Query native Windows CPU architecture via kernel32!GetNativeSystemInfo.

    Never consults PROCESSOR_ARCHITECTURE or other environment variables, so
    stripped or spoofed MCP client environments cannot break or bypass checks.
    """
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_native_system_info = kernel32.GetNativeSystemInfo
        get_native_system_info.argtypes = [ctypes.POINTER(_SystemInfo)]
        get_native_system_info.restype = None
        info = _SystemInfo()
        get_native_system_info(ctypes.byref(info))
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return _WINDOWS_NATIVE_ARCHS.get(info.wProcessorArchitecture)


def _platform():
    if os.name == "nt" and sys.platform == "win32":
        if ctypes.sizeof(ctypes.c_void_p) == 8 and _windows_native_arch() in {"amd64", "arm64"}:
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
            _reject("concurrent_mutation")
        pieces.append(piece)
    if count != size:
        _reject("concurrent_mutation")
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
    result = {}
    digests = {}
    for selector, handle, _, initial in files:
        data = _bounded_read(reader, handle, initial.size)
        result[selector] = data
        digests[selector] = hashlib.sha256(data).digest()
    reader.check_dirs()
    for selector, handle, location, initial in files:
        if reader.state(handle, location) != initial:
            _reject("concurrent_mutation")
        reader.rewind(handle)
        again = _bounded_read(reader, handle, initial.size)
        if hashlib.sha256(again).digest() != digests[selector] or again != result[selector]:
            _reject("concurrent_mutation")
    reader.check_dirs()
    for _, handle, location, initial in files:
        if reader.state(handle, location) != initial:
            _reject("concurrent_mutation")
    return result


def _map_os_error(exc):
    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) == errno.ELOOP:
            return "reparse_point"
        if getattr(exc, "errno", None) in (errno.ENOENT, errno.ENOTDIR):
            return "not_found"
    return "generic"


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
                _reject("unsupported_platform")
            return _snapshot(reader, root, selected, max_file_bytes, max_total_bytes)
    except ConfinedError as exc:
        raise ConfinedError(exc.reason) from None
    except (OSError, ValueError, OverflowError, TypeError, NotImplementedError) as exc:
        # Do not retain the raw OS exception as a visible chained traceback.
        raise ConfinedError(_map_os_error(exc)) from None


def read_confined_file(path: str | Path, max_file_bytes: int = 65536) -> bytes:
    """Read a single human-supplied file (such as a policy manifest) via confined handles.

    Unlike corpus selectors, the filename may contain mixed-case ASCII characters,
    but all ancestor directories and the file itself remain pinned against symlinks,
    junctions, cloud reparse points, hardlinks, and concurrent mutation.
    """
    try:
        raw = _root_text(path)
        if type(max_file_bytes) is not int or max_file_bytes < 0:
            _reject()
        backend = _platform()
        with ExitStack() as handles:
            if backend == "windows":
                norm = raw.replace("/", "\\")
                drive, tail = ntpath.splitdrive(norm)
                if norm.startswith("\\\\") or (drive and not tail.startswith("\\")):
                    _reject()
                for part in tail.split("\\"):
                    if part and part != "." and (
                        part == ".." or part.endswith((".", " "))
                        or ":" in part or part.split(".")[0].lower() in _RESERVED
                    ):
                        _reject()
                absolute = ntpath.abspath(norm)
                parent, name = ntpath.split(absolute)
                if not parent or not name or name.endswith(":"):
                    _reject()
                reader = _Windows(handles)
                reader.prepare(parent)
                handle, location = reader.open_human_file(name)
            elif backend == "posix":
                if ".." in raw.split("/") or raw.startswith("//"):
                    _reject()
                absolute = os.path.abspath(raw)
                parent, name = os.path.split(absolute)
                if (not parent or not name or name in (".", "..")
                        or name.endswith((".", " ")) or ":" in name
                        or name.split(".")[0].lower() in _RESERVED):
                    _reject()
                reader = _Posix(handles)
                reader.prepare(parent)
                handle, location = reader.open_file(name)
            else:
                _reject("unsupported_platform")
            initial = reader.state(handle, location)
            if initial.size < 0 or initial.size > max_file_bytes:
                _reject()
            data = _bounded_read(reader, handle, initial.size)
            digest = hashlib.sha256(data).digest()
            reader.check_dirs()
            if reader.state(handle, location) != initial:
                _reject("concurrent_mutation")
            reader.rewind(handle)
            again = _bounded_read(reader, handle, initial.size)
            if hashlib.sha256(again).digest() != digest or again != data:
                _reject("concurrent_mutation")
            reader.check_dirs()
            if reader.state(handle, location) != initial:
                _reject("concurrent_mutation")
            return data
    except ConfinedError as exc:
        raise ConfinedError(exc.reason) from None
    except (OSError, ValueError, OverflowError, TypeError, NotImplementedError) as exc:
        raise ConfinedError(_map_os_error(exc)) from None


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
        try:
            fd = self._hold(os.open(name, self.dir_flags, dir_fd=parent))
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                try:
                    if stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                        _reject("reparse_point")
                except OSError:
                    pass
            raise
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
        if not stat.S_ISREG(info.st_mode):
            _reject()
        if info.st_nlink != 1:
            _reject("hardlink")
        parent, name = location
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if self._identity(named) != self._identity(info):
            _reject("concurrent_mutation")
        if named.st_nlink != 1:
            _reject("hardlink")
        return _State(self._identity(info), info.st_size, (info.st_mtime_ns, info.st_ctime_ns))

    def check_dirs(self):
        for parent, name, fd, identity in self.edges:
            if (self._identity(os.fstat(fd)) != identity
                    or self._identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != identity):
                _reject("concurrent_mutation")

    def read(self, fd, count):
        return os.read(fd, count)

    def rewind(self, fd):
        os.lseek(fd, 0, os.SEEK_SET)


class _Windows:
    """Win64 ABI (x64 & ARM64). Absolute descendant opens are pinned by held parent handles."""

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

        class FileIdInfo(ctypes.Structure):
            _fields_ = [("volume", ctypes.c_ulonglong), ("file_id", ctypes.c_ubyte * 16)]

        self.FileInfo, self.BasicInfo, self.StandardInfo = FileInfo, BasicInfo, StandardInfo
        self.FileIdInfo = FileIdInfo
        self.handles, self.dirs, self.volume, self.filesystem = handles, {}, None, None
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

    @staticmethod
    def _reject_win_error(error):
        if error in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
            _reject("not_found")
        if error in (32, 33):  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
            _reject("sharing_violation")
        _reject()

    def _open(self, path, directory):
        # Directories ALWAYS share only reads (dwShareMode=1). Directory write
        # handles permit transient FSCTL_SET_REPARSE_POINT / restore attacks,
        # which final metadata checks alone cannot exclude. FILE_LIST_DIRECTORY
        # is essential: attribute-only opens do NOT participate in sharing
        # enforcement, even with share=READ. No directory listing is performed.
        #
        # Regular files first request share=READ only. If an editor already
        # holds the file open for writing without DELETE access
        # (ERROR_SHARING_VIOLATION), retry once with FILE_SHARE_READ |
        # FILE_SHARE_WRITE (3), still denying FILE_SHARE_DELETE so rename,
        # unlink, and replacement stay impossible. Any concurrent write during
        # the snapshot is caught by double-read SHA-256 and metadata checks.
        invalid = ctypes.c_void_p(-1).value
        access = 0x81 if directory else 0x80000000
        flags = 0x02000000 | 0x00200000
        handle = self.create("\\\\?\\" + path, access, 1, None, 3, flags, None)
        if handle is None or handle == invalid:
            error = ctypes.get_last_error()
            if not directory and error == 32:
                handle = self.create("\\\\?\\" + path, access, 3, None, 3, flags, None)
                if handle is None or handle == invalid:
                    self._reject_win_error(ctypes.get_last_error())
            else:
                self._reject_win_error(error)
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
        if (info.attributes & _WINDOWS_REPARSE_OR_CLOUD
                or basic.attributes & _WINDOWS_REPARSE_OR_CLOUD):
            _reject("reparse_point")
        if (bool(info.attributes & 0x10) != directory
                or bool(basic.attributes & 0x10) != directory
                or bool(standard.directory) != directory or standard.delete_pending
                or (self.volume is not None and info.volume != self.volume)):
            _reject()
        if not directory and (info.links != 1 or standard.links != 1):
            _reject("hardlink")
        if directory:
            # FILE_CASE_SENSITIVE_INFO. On NTFS, unknown support/flags fail closed
            # on every ancestor. ReFS does not support per-directory case sensitivity,
            # so unsupported-query errors are tolerated only on ReFS while exact
            # _final_path component matching remains enforced.
            flags = ctypes.c_uint32()
            if self.extra(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)):
                if flags.value:
                    _reject("case_sensitive_dir")
            else:
                error = ctypes.get_last_error()
                if self.filesystem != "ReFS" or error not in _REFS_CS_UNSUPPORTED_ERRORS:
                    _reject("case_sensitive_dir")
        # Root spelling comes from held verified handles. Selected components
        # must match exactly, even on ordinary case-insensitive NTFS/ReFS directories.
        if self._final_path(handle).rstrip("\\") != path.rstrip("\\"):
            _reject()
        size = (info.size_high << 32) | info.size_low
        if not directory and size != standard.size:
            _reject()
        if self.filesystem == "ReFS":
            # ReFS uses 128-bit file identifiers; require FileIdInfo (class 18).
            file_id = self.FileIdInfo()
            if not self.extra(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id)):
                _reject("unsupported_filesystem")
            identity = (info.volume, file_id.volume, bytes(file_id.file_id), directory)
        else:
            identity = (info.volume, info.index_high, info.index_low, directory)
        return _State(identity, size,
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

    def open_human_file(self, name):
        path = ntpath.join(self.root, name)
        handle = self._open(path, False)
        actual = self._final_path(handle)
        if (ntpath.dirname(actual) != self.root.rstrip("\\")
                or self.compare_name(ntpath.basename(actual), -1, name, -1, True) != 2):
            _reject()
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
            _reject("remote_volume")
        handle = self._open(current, True)
        filesystem = ctypes.create_unicode_buffer(32)
        if not self.volume_info(handle, None, 0, None, None, None, filesystem, len(filesystem)):
            _reject("unsupported_filesystem")
        if filesystem.value not in _WINDOWS_ALLOWED_FS:
            _reject("unsupported_filesystem")
        self.filesystem = filesystem.value
        actual = self._final_path(handle)
        if actual != current:
            _reject()
        initial = self._inspect(handle, actual, True)
        self.dirs[actual] = (handle, initial.identity)
        self.volume = initial.identity[0]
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
                _reject("concurrent_mutation")

    def read(self, handle, count):
        buffer = ctypes.create_string_buffer(count)
        read = ctypes.c_ulong()
        if not self.read_file(handle, buffer, count, ctypes.byref(read), None):
            _reject()
        return buffer.raw[:read.value]

    def rewind(self, handle):
        if not self.seek(handle, 0, None, 0):
            _reject()
