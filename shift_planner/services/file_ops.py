from __future__ import annotations

import errno
import os
import shutil
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

RETRYABLE_WINERRORS = {5, 32, 33}
RETRYABLE_ERRNOS = {errno.EACCES, errno.EPERM}
DEFAULT_ATTEMPTS = 6
DEFAULT_DELAY_SECONDS = 0.2


class FileBusyError(RuntimeError):
    """Raised when Windows keeps a file locked after retrying."""


def require_local_path(path: Path) -> None:
    resolved = path.resolve()
    if str(path).startswith(("\\\\", "//")) or str(resolved).startswith(("\\\\", "//")):
        raise ValueError("SQLiteの保存先と作業先にはローカルディスクを指定してください。")
    if os.name == "nt":
        import ctypes

        # Reject mapped network drives and unknown volumes as well as UNC paths.
        if ctypes.windll.kernel32.GetDriveTypeW(resolved.anchor) not in (2, 3, 6):
            raise ValueError("SQLiteの保存先がローカルディスクか確認できません。")


@contextmanager
def exclusive_file(path: Path):
    """Keep one stable lock file: removing it could split contenders across inodes."""
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                raise
            raise FileBusyError("NAS同期が進行中です。再確認してください。") from error
        yield


def _is_retryable_file_error(error: OSError) -> bool:
    winerror = getattr(error, "winerror", None)
    if winerror in RETRYABLE_WINERRORS:
        return True
    if error.errno in RETRYABLE_ERRNOS:
        return True
    return isinstance(error, PermissionError)


def _busy_message(action: str, path: Path | str, error: OSError) -> str:
    return (
        f"別のプロセスが使用中のため、{action}できません: {path}。"
        "ShiftPlannerを別PC/別ウィンドウで開いていないか、"
        "NAS同期ソフトやウイルス対策が処理中でないか確認してから再実行してください。"
    )


def retry_file_operation(
    action: str,
    path: Path | str,
    operation: Callable[[], T],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
) -> T:
    if attempts < 1:
        raise ValueError("attempts must be at least 1")

    last_error: OSError | None = None
    for index in range(attempts):
        try:
            return operation()
        except OSError as error:
            if not _is_retryable_file_error(error):
                raise
            last_error = error
            if index >= attempts - 1:
                break
            time.sleep(delay_seconds * (index + 1))

    assert last_error is not None
    raise FileBusyError(_busy_message(action, path, last_error)) from last_error


def safe_copy2(source: Path | str, destination: Path | str) -> Path:
    return retry_file_operation(
        "コピー",
        destination,
        lambda: Path(shutil.copy2(source, destination)),
    )


def safe_replace(source: Path | str, destination: Path | str) -> Path:
    source_path = Path(source)
    destination_path = Path(destination)
    return retry_file_operation(
        "置換",
        destination_path,
        lambda: source_path.replace(destination_path),
    )


def safe_unlink(path: Path | str, *, missing_ok: bool = False) -> None:
    target = Path(path)
    retry_file_operation(
        "削除",
        target,
        lambda: target.unlink(missing_ok=missing_ok),
    )


def safe_rmtree(path: Path | str, *, ignore_missing: bool = False) -> None:
    target = Path(path)
    if ignore_missing and not target.exists():
        return
    retry_file_operation(
        "削除",
        target,
        lambda: shutil.rmtree(target),
    )
