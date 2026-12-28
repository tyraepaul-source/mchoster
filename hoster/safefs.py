"""File access confined to one server's data directory.

The Minecraft server (and any plugin its owner uploads) can write anything
into its data directory, including symlinks pointing at the host. So paths are
never resolved and then opened: each component is opened relative to the
previous one with O_NOFOLLOW, which leaves no window for swapping a directory
for a symlink between a check and the open.
"""
import contextlib
import os
import secrets
import shutil
import stat
from pathlib import Path

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
CHUNK = 1 << 20


class FsError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def split(rel: str) -> list[str]:
    parts = [p for p in (rel or "").split("/") if p not in ("", ".")]
    if ".." in parts or "\0" in (rel or "") or "\\" in (rel or ""):
        raise FsError("invalid path")
    return parts


@contextlib.contextmanager
def _open_dir(base, parts, create=False):
    fd = os.open(base, _DIR_FLAGS)
    try:
        for part in parts:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    except FileNotFoundError as exc:
        raise FsError("no such file or folder", 404) from exc
    except (NotADirectoryError, FileExistsError) as exc:
        raise FsError("not a folder") from exc
    except OSError as exc:
        if exc.errno in (40,):  # ELOOP: a symlink was in the way
            raise FsError("symbolic links are not accessible", 403) from exc
        raise FsError(exc.strerror or "file error") from exc
    finally:
        os.close(fd)


def listdir(base, rel="") -> list[dict]:
    out = []
    with _open_dir(base, split(rel)) as fd:
        for name in os.listdir(fd):
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            if not is_dir and not stat.S_ISREG(st.st_mode):
                continue
            if name.startswith(".mchoster-"):
                continue
            out.append({"name": name, "dir": is_dir,
                        "size": None if is_dir else st.st_size,
                        "mtime": int(st.st_mtime)})
    return sorted(out, key=lambda e: (not e["dir"], e["name"].lower()))


def open_read(base, rel):
    """Return (file object, size) for a regular file."""
    parts = split(rel)
    if not parts:
        raise FsError("not a file")
    with _open_dir(base, parts[:-1]) as fd:
        # O_NONBLOCK so opening a FIFO someone planted can't hang the agent.
        f = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=fd)
    st = os.fstat(f)
    if not stat.S_ISREG(st.st_mode):
        os.close(f)
        raise FsError("not a file")
    return os.fdopen(f, "rb"), st.st_size


def read_text(base, rel, limit=1 << 20) -> str:
    try:
        fh, _ = open_read(base, rel)
    except FsError:
        return ""
    with fh:
        return fh.read(limit).decode("utf-8", "replace")


def write(base, rel, reader, length: int):
    """Stream ``length`` bytes from ``reader`` into rel, atomically."""
    parts = split(rel)
    if not parts:
        raise FsError("a file name is required")
    with _open_dir(base, parts[:-1], create=True) as fd:
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISDIR(os.stat(parts[-1], dir_fd=fd, follow_symlinks=False).st_mode):
                raise FsError("a folder with that name already exists")
        tmp = f".mchoster-{secrets.token_hex(6)}"
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                      0o644, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as fh:
                left = length
                while left > 0:
                    chunk = reader.read(min(CHUNK, left))
                    if not chunk:
                        raise FsError("upload was cut short")
                    fh.write(chunk)
                    left -= len(chunk)
            os.replace(tmp, parts[-1], src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)
            raise


def write_text(base, rel, text: str):
    import io
    data = text.encode()
    write(base, rel, io.BytesIO(data), len(data))


def mkdir(base, rel):
    parts = split(rel)
    if not parts:
        raise FsError("a folder name is required")
    with _open_dir(base, parts, create=True):
        pass


def delete(base, rel):
    parts = split(rel)
    if not parts:
        raise FsError("refusing to delete the server's root folder")
    with _open_dir(base, parts[:-1]) as fd:
        st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)     # missing: 404
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(parts[-1], dir_fd=fd)
        else:
            os.unlink(parts[-1], dir_fd=fd)


def move(base, src, dst, to=None):
    """Rename within the server (or into another one's folder), replacing a file
    but never following links."""
    a, b = split(src), split(dst)
    if not a or not b:
        raise FsError("a file name is required")
    with _open_dir(base, a[:-1]) as fa, _open_dir(to or base, b[:-1], create=True) as fb:
        os.replace(a[-1], b[-1], src_dir_fd=fa, dst_dir_fd=fb)


def usage_bytes(base) -> int:
    total = 0
    stack = [str(base)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def ensure_base(base: Path):
    base.mkdir(parents=True, exist_ok=True)
