"""Install the timed validator's filesystem policy in a fresh process before exec."""

import contextlib
import ctypes
import errno
import json
import os
import platform
import stat
import struct
import sys
from enum import StrEnum
from pathlib import Path


def _macos(paths: tuple[Path, ...]) -> None:
    """Pass paths as sandbox parameters, never as executable profile text."""
    sandbox = ctypes.CDLL("/usr/lib/libsandbox.dylib", use_errno=True)
    profile = ["(version 1)", "(allow default)", "(deny file-write*)", '(allow file-write* (literal "/dev/null"))']
    parameters = []
    for index, path in enumerate(paths):
        key = f"WRITE_{index}"
        parameters.extend((key.encode(), os.fsencode(path)))
        selector = "subpath" if path.is_dir() else "literal"
        profile.append(f'(allow file-write* ({selector} (param "{key}")))')
    values = (ctypes.c_char_p * (len(parameters) + 1))(*parameters, None)
    if sandbox.sandbox_init_with_parameters("\n".join(profile).encode(), 0, values, None):
        raise PermissionError(ctypes.get_errno() or errno.EPERM, "cannot install validator write rules")


def _restrict_linux_metadata() -> None:
    """Landlock mediates file contents and directory entries, but not metadata updates."""
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.restype = ctypes.c_void_p
    allow, deny = 0x7FFF0000, 0x00050000 | errno.EPERM  # SCMP_ACT_ALLOW, SCMP_ACT_ERRNO
    policy = ctypes.c_void_p(seccomp.seccomp_init(allow))
    if not policy:
        raise OSError(errno.ENOMEM, "cannot allocate validator metadata policy")
    try:
        names = [
            "fchmod",
            "fchmodat",
            "fchown",
            "fchownat",
            "utimensat",
            "setxattr",
            "lsetxattr",
            "fsetxattr",
            "removexattr",
            "lremovexattr",
            "fremovexattr",
            "io_uring_setup",  # asynchronous xattr updates do not use the filtered syscalls
        ]
        if platform.machine() == "x86_64":
            names.extend(("chmod", "chown", "lchown", "utime", "utimes", "futimesat"))
        numbers = [seccomp.seccomp_syscall_resolve_name(name.encode()) for name in names]
        # Newer calls share numbers on both supported ABIs, even with older libseccomp tables.
        numbers.extend((452, 463, 466))  # fchmodat2, setxattrat, removexattrat
        for number in numbers:
            if number < 0 or seccomp.seccomp_rule_add(policy, deny, number, 0) < 0:
                raise OSError(errno.ENOTSUP, "cannot restrict validator metadata updates")
        if seccomp.seccomp_load(policy) < 0:
            raise OSError(errno.EPERM, "cannot install validator metadata policy")
    finally:
        seccomp.seccomp_release(policy)


def _linux(paths: tuple[Path, ...]) -> None:
    """Landlock ABI 3 covers truncation as well as opening, creating, renaming and removing files."""
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise OSError(errno.ENOTSUP, "unsupported Landlock architecture")
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result: int) -> int:
        if result < 0:
            raise OSError(ctypes.get_errno(), "cannot install validator write rules")
        return result

    create, add, restrict = 444, 445, 446
    if checked(libc.syscall(create, None, 0, 1)) < 3:
        raise OSError(errno.ENOTSUP, "Landlock ABI 3 required")
    file_rights = (1 << 1) | (1 << 14)  # WRITE_FILE and TRUNCATE
    rights = file_rights | sum(1 << bit for bit in range(4, 14))  # REMOVE_DIR through REFER
    rules = checked(libc.syscall(create, struct.pack("=Q", rights), 8, 0))
    try:
        for path in (*paths, Path(os.devnull)):
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            try:
                rule = struct.pack("=Qi", rights if stat.S_ISDIR(os.fstat(fd).st_mode) else file_rights, fd)
                checked(libc.syscall(add, rules, 1, rule, 0))
            finally:
                os.close(fd)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(restrict, rules, 0))
        _restrict_linux_metadata()
    finally:
        os.close(rules)


class OutputKind(StrEnum):
    """Filesystem shapes authorized by a process validation grant."""

    FILE = "file"
    DIRECTORY = "directory"
    LOG = "log"


def _require_private_file(path: str, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(errno.EPERM, "non-regular validator output", path)
    if info.st_nlink != 1:
        raise PermissionError(errno.EPERM, "validator output has multiple hard links", path)


def require_private_output(path: Path, kind: OutputKind) -> None:
    """Reject aliases at the granted root and scan existing trees without following links."""
    if path.resolve() != path or path.parent == path:
        raise PermissionError(errno.EPERM, "aliased validator output", str(path))
    try:
        root = path.lstat()
    except FileNotFoundError:
        return
    if kind is OutputKind.FILE or (kind is OutputKind.LOG and not stat.S_ISDIR(root.st_mode)):
        _require_private_file(str(path), root)
        return
    if not stat.S_ISDIR(root.st_mode):
        raise PermissionError(errno.EPERM, "expected validator output directory", str(path))
    _check_tree(path, archive=kind is OutputKind.LOG)


def _undo_creation(path: Path, created: os.stat_result) -> None:
    """Remove only our own untouched placeholder. Never recursively delete output."""
    with contextlib.suppress(FileNotFoundError):
        current = path.lstat()
        if not os.path.samestat(created, current):
            return
        if stat.S_ISDIR(current.st_mode):
            try:
                path.rmdir()
            except OSError as error:
                if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                    raise
        elif current.st_size == 0 and current.st_nlink == 1 and current.st_ctime_ns == created.st_ctime_ns and current.st_mtime_ns == created.st_mtime_ns:
            path.unlink()


def prepare_outputs(grants: dict[str, str], rollback: contextlib.ExitStack, placeholders: contextlib.ExitStack) -> None:
    """Preflight all grants, then register setup changes with the unconfined parent."""
    if sys.platform not in {"linux", "darwin"}:
        raise OSError(errno.ENOTSUP, "no validator write isolation on this host")
    for name, kind in grants.items():
        require_private_output(Path(name), OutputKind(kind))
    for name, kind in grants.items():
        path = Path(name)
        if path.exists(follow_symlinks=False):
            continue
        parent = path if kind == "directory" else path.parent
        missing = []
        while not parent.exists(follow_symlinks=False):
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
            rollback.callback(_undo_creation, directory, directory.lstat())
        if kind in {"file", "log"}:
            # Bind an exact file before confinement. Never grant its parent.
            path.touch(mode=0o600, exist_ok=False)
            placeholders.callback(_undo_creation, path, path.lstat())


def _check_tree(path: Path, *, archive: bool) -> None:
    """Verify the private directory without following links during traversal."""
    pending = [str(path)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISLNK(info.st_mode):
                    if archive:
                        continue  # Archive a link as a link. Its target receives no grant.
                    # Relative library links and virtual environment interpreters
                    # do not convey write access to the linked object.
                    target = Path(entry.path).resolve(strict=True)
                    if not target.is_relative_to(path) and not (target.is_file() and os.access(target, os.X_OK)):
                        raise PermissionError(errno.EPERM, "shared validator output", entry.path)
                else:
                    _require_private_file(entry.path, info)


def main() -> None:
    """Close the setup channel on successful exec, reporting any earlier failure."""
    channel = int(sys.argv[1])
    os.set_inheritable(channel, False)  # noqa: FBT003 - positional-only OS interface
    try:
        executable = Path(sys.argv[3])
        if not stat.S_ISREG(executable.stat().st_mode) or not os.access(executable, os.X_OK):
            raise PermissionError(errno.EACCES, "validator executable is unavailable")
        grants = json.loads(sys.argv[2])
        paths = tuple(map(Path, grants))
        for path, kind in zip(paths, grants.values(), strict=True):
            require_private_output(path, OutputKind(kind))
        if sys.platform == "darwin":
            _macos(paths)
        elif sys.platform == "linux":
            _linux(paths)
        else:
            raise OSError(errno.ENOTSUP, "no validator write isolation on this host")
        os.write(channel, b"ready")
        os.execv(sys.argv[3], sys.argv[3:])  # noqa: S606 -- exact absolute shell from the dispatch
    except OSError as error:
        os.write(channel, str(error.errno or errno.EPERM).encode())
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
