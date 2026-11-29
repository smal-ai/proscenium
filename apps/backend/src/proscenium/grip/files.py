"""Bounded, descriptor-relative Grip file snapshots and atomic publication."""

import ctypes
import errno
import fcntl
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

LIMIT = 1024 * 1024
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_RENAME_EXCHANGE = 2  # Linux UAPI (linux/fs.h)
_LIBC = ctypes.CDLL(None, use_errno=True)


class FileChanged(ValueError):
    """The approved pathname or inode can no longer be proved."""


class PublicationConflict(FileChanged):
    """The planned publication was not applied or was positively restored."""


@contextmanager
def parent_directory(path: Path) -> Iterator[int]:
    if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
        raise FileChanged("Expected a canonical file path.")
    fd = os.open("/", _DIR)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _inode(info: os.stat_result) -> tuple[str, str]:
    return str(info.st_dev), str(info.st_ino)


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
        info.st_mode,
        info.st_uid,
    )


@dataclass(frozen=True)
class FileState:
    data: bytes | None
    identity: tuple[str, ...] | None
    parent: tuple[str, str]
    mode: int = 0o600

    @property
    def sha256(self) -> str | None:
        return hashlib.sha256(self.data).hexdigest() if self.data is not None else None

    def evidence(self) -> dict[str, Any]:
        return {
            "existed": self.data is not None,
            "sha256": self.sha256,
            "inode": self.identity,
            "parent": self.parent,
            "mode": self.mode,
        }


def _named_stat(directory: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read_open(fd: int, directory: int, name: str) -> FileState:
    parent = _inode(os.fstat(directory))
    before = os.fstat(fd)
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_uid != os.getuid()
        or before.st_nlink != 1
        or before.st_size > LIMIT
    ):
        raise FileChanged("Expected a bounded, owner-owned regular file without links.")
    os.lseek(fd, 0, os.SEEK_SET)
    with os.fdopen(os.dup(fd), "rb") as stream:
        data = stream.read(LIMIT + 1)
    after = os.fstat(fd)
    named = _named_stat(directory, name)
    if (
        len(data) != after.st_size
        or len(data) > LIMIT
        or _metadata(before) != _metadata(after)
        or named is None
        or _metadata(named) != _metadata(after)
    ):
        raise FileChanged("The file changed during inspection.")
    return FileState(
        data,
        (*_inode(after), str(after.st_mtime_ns), str(after.st_ctime_ns)),
        parent,
        stat.S_IMODE(after.st_mode) & 0o777,
    )


def _read(directory: int, name: str) -> FileState:
    try:
        fd = os.open(name, _READ, dir_fd=directory)
    except FileNotFoundError:
        return FileState(None, None, _inode(os.fstat(directory)))
    try:
        return _read_open(fd, directory, name)
    finally:
        os.close(fd)


def snapshot(path: Path) -> FileState:
    with parent_directory(path) as directory:
        return _read(directory, path.name)


@contextmanager
def _original(directory: int, name: str, expected: FileState) -> Iterator[int | None]:
    if expected.data is None:
        if _named_stat(directory, name) is not None:
            raise PublicationConflict("A competing writer created the target.")
        yield None
        return
    try:
        fd = os.open(name, _READ, dir_fd=directory)
    except OSError as exc:
        raise PublicationConflict(
            "The approved file can no longer be opened without following links."
        ) from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise PublicationConflict(
                "Could not acquire an exclusive lock on the approved file."
            ) from exc
        if _read_open(fd, directory, name) != expected:
            raise PublicationConflict("The approved file precondition changed.")
        yield fd
    finally:
        os.close(fd)


def _rename_exchange(directory: int, source: str, target: str) -> None:
    """An exchange is the only supported way to replace a previously approved inode."""
    renameat2 = getattr(_LIBC, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    if renameat2(directory, os.fsencode(source), directory, os.fsencode(target), _RENAME_EXCHANGE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _same_inode(info: os.stat_result | None, expected: tuple[str, str]) -> bool:
    return info is not None and _inode(info) == expected


def _published(
    directory: int, name: str, inode: tuple[str, str], mode: int, content: bytes
) -> bool:
    state = _read(directory, name)
    return (
        state.identity is not None
        and state.identity[:2] == inode
        and state.data == content
        and state.mode == mode
    )


def _same_displaced(info: os.stat_result | None, original: os.stat_result) -> bool:
    # rename changes ctime. Verify the remaining identity and content metadata.
    return (
        info is not None
        and _metadata(info)[:4] == _metadata(original)[:4]
        and _metadata(info)[5:] == _metadata(original)[5:]
    )


def _restore(
    directory: int,
    temporary: str,
    path: Path,
    new_inode: tuple[str, str],
    displaced: os.stat_result | None,
) -> None:
    target = path.name
    # Restoring is itself a checked exchange. If a third writer wins another
    # race, retain the displaced names instead of unlinking someone else's file.
    if displaced is None or not _same_displaced(_named_stat(directory, temporary), displaced):
        raise FileChanged("The displaced file changed before restoration.")
    if not _same_inode(_named_stat(directory, target), new_inode):
        raise FileChanged("The competing file could not be restored safely.")
    _rename_exchange(directory, temporary, target)
    if not _same_inode(_named_stat(directory, temporary), new_inode) or not _same_displaced(
        _named_stat(directory, target), displaced
    ):
        raise FileChanged("The restoration could not be verified.")
    os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)
    with parent_directory(path) as current:
        if _inode(os.fstat(current)) != _inode(os.fstat(directory)) or not _same_displaced(
            _named_stat(directory, target), displaced
        ):
            raise FileChanged("The restored pathname changed before verification.")
    raise PublicationConflict(
        "The target changed during publication. The competing file was restored."
    )


def replace(path: Path, expected: FileState, content: bytes) -> None:
    with (
        parent_directory(path) as directory,
        _original(directory, path.name, expected) as original_fd,
    ):
        if _inode(os.fstat(directory)) != expected.parent:
            raise PublicationConflict("The approved parent directory changed.")
        temporary = ".grip-" + uuid4().hex
        fd = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        inode = _inode(os.fstat(fd))
        remove_temporary = True
        try:
            # Hold the staged descriptor until settlement so its inode cannot
            # be recycled while it is used as publication/restoration evidence.
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(content)
                stream.flush()
                os.fchmod(stream.fileno(), expected.mode)
                os.fsync(stream.fileno())
            with parent_directory(path) as current:
                if _inode(os.fstat(current)) != expected.parent:
                    raise PublicationConflict("The approved parent directory changed.")
                if not _same_inode(_named_stat(directory, temporary), inode):
                    raise FileChanged("The prepared replacement inode changed.")
                if original_fd is None:
                    try:
                        os.link(
                            temporary,
                            path.name,
                            src_dir_fd=directory,
                            dst_dir_fd=directory,
                            follow_symlinks=False,
                        )
                    except FileExistsError as exc:
                        raise PublicationConflict("A competing writer created the target.") from exc
                    if not _same_inode(_named_stat(directory, temporary), inode) or not _same_inode(
                        _named_stat(directory, path.name), inode
                    ):
                        raise FileChanged("The published inode could not be verified.")
                    os.unlink(temporary, dir_fd=directory)
                    remove_temporary = False
                else:
                    if _read_open(original_fd, directory, path.name) != expected:
                        raise PublicationConflict("The approved file changed before publication.")
                    try:
                        _rename_exchange(directory, temporary, path.name)
                    except OSError as exc:
                        if exc.errno in {
                            errno.ENOSYS,
                            errno.EINVAL,
                            errno.EOPNOTSUPP,
                            errno.EXDEV,
                            errno.ENOENT,
                        }:
                            raise PublicationConflict(
                                "Atomic exchange is unavailable or the approved target disappeared."
                            ) from exc
                        raise
                    # The temporary name now belongs to the displaced writer.
                    # Generic exception cleanup must never destroy it.
                    remove_temporary = False
                    displaced = _named_stat(directory, temporary)
                    approved = False
                    if (
                        displaced is not None
                        and expected.identity is not None
                        and _inode(displaced) == expected.identity[:2]
                    ):
                        try:
                            saved = _read_open(original_fd, directory, temporary)
                            approved = (
                                saved.sha256 == expected.sha256 and saved.mode == expected.mode
                            )
                        except (OSError, FileChanged):
                            pass
                    if not approved:
                        _restore(directory, temporary, path, inode, displaced)
                    if not _published(directory, path.name, inode, expected.mode, content):
                        raise FileChanged("The published inode could not be verified.")
                    if displaced is None or not _same_displaced(
                        _named_stat(directory, temporary), displaced
                    ):
                        raise FileChanged("The displaced file changed before settlement.")
                    os.unlink(temporary, dir_fd=directory)
            os.fsync(directory)
            with parent_directory(path) as current:
                if _inode(os.fstat(current)) != expected.parent or not _published(
                    directory, path.name, inode, expected.mode, content
                ):
                    raise FileChanged("The replacement could not be verified.")
        finally:
            try:
                if remove_temporary and _same_inode(_named_stat(directory, temporary), inode):
                    os.unlink(temporary, dir_fd=directory)
            finally:
                os.close(fd)
