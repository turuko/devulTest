"""Files a sandboxed unit wrote are hostile input (decision 166). Whatever ran there - an agent with a
shell, a patch's code - could have left a link where a file should be, a folder it made unreadable,
or a file too big to hold. Everything the coordinator reads from a unit's folder comes through here:
never following a link, only a regular file, never more than a limit. Read after the unit has
stopped, so nothing can change what is checked between the check and the read."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path


def plain_folder(top: Path, folder: Path) -> bool:
    """Whether `folder` lies under `top` through real folders only - no component a link."""
    try:
        parts = folder.relative_to(top).parts
    except ValueError:
        return False
    if ".." in parts:
        return False
    path = top
    for part in ("", *parts):
        path = path / part if part else path
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return False
        except OSError:
            return False
    return True


def read_bytes(path: Path, limit: int) -> bytes | None:
    """The file's bytes if it is a regular file of at most `limit` bytes; None if it is absent, a
    link, anything but a file, or bigger. Its folder must already be known to be plain."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:                       # grew while being read
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_text(path: Path, limit: int) -> str | None:
    data = read_bytes(path, limit)
    return None if data is None else data.decode("utf-8", errors="replace")


def tail_text(path: Path, limit: int) -> str:
    """The end of a log of any size - its last `limit` bytes - or nothing if it is not a plain file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return ""
        os.lseek(fd, max(0, info.st_size - limit), os.SEEK_SET)
        return os.read(fd, limit).decode("utf-8", errors="replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def read_json(path: Path, limit: int = 1 << 20) -> dict | None:
    text = read_text(path, limit)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def remove_tree(top: Path) -> list[str]:
    """Removes a folder whatever was done to it - folders made unreadable, links anywhere (removed,
    never followed) - without recursion, so no depth stops it. Returns what could not be removed."""
    problems: list[str] = []
    stack, folders = [top], []
    while stack:
        path = stack.pop()
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        except OSError as e:
            problems.append(f"{path}: {e}")
            continue
        if not stat.S_ISDIR(mode):
            try:
                os.unlink(path)
            except OSError as e:
                problems.append(f"{path}: {e}")
            continue
        try:
            os.chmod(path, 0o700)                   # ours again after the unit's stop; open it to list
        except OSError:
            pass
        folders.append(path)
        try:
            with os.scandir(path) as entries:
                stack.extend(Path(e.path) for e in entries)
        except OSError as e:
            problems.append(f"{path}: {e}")
    for folder in reversed(folders):                # children were found after their parents
        try:
            os.rmdir(folder)
        except FileNotFoundError:
            pass
        except OSError as e:
            problems.append(f"{folder}: {e}")
    return problems


def share_with_unit(top: Path) -> None:
    """A tree the coordinator made, opened to a unit's user through the group: folders 2770 (new
    files inherit the group), files 660, or 770 if executable. Links are left as they are."""
    for folder, _, files in os.walk(top):
        os.chmod(folder, 0o2770)
        for name in files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            if stat.S_ISREG(mode):
                os.chmod(path, 0o660 | (0o110 if mode & 0o100 else 0))