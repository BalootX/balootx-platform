"""Small, durable filesystem writes shared by governed artifact producers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from typing import BinaryIO


@contextmanager
def staged_render_output(destination: Path) -> Iterator[Path]:
    """Let a renderer claim a fresh directory before moving its finished files."""
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".baloot-render-", dir=destination
    ) as temporary:
        rendered = Path(temporary) / "rendered"
        yield rendered
        for artifact in rendered.iterdir():
            artifact.replace(destination / artifact.name)


def _replace(source: Path, destination: Path) -> None:
    try:
        source.replace(destination)
    except OSError as exc:
        raise OSError(
            exc.errno,
            "Could not atomically replace the output file. "
            "Close any program using it and check directory permissions.",
            None,
            getattr(exc, "winerror", None),
        ) from None


def acquire_file_lock(path: Path) -> BinaryIO:
    """Acquire an exclusive lock that the OS releases when the handle closes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        handle.close()
        raise
    return handle


def atomic_write_text(
    path: Path,
    value: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = "\n",
    fsync: bool = False,
) -> None:
    """Write a complete sibling file, then atomically publish it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
            encoding=encoding,
            newline=newline,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(value)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        _replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
