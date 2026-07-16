from __future__ import annotations

import errno
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

RETRYABLE_WINERRORS = {5, 32, 33}
RETRYABLE_ERRNOS = {errno.EACCES, errno.EPERM}
DEFAULT_ATTEMPTS = 6
DEFAULT_DELAY_SECONDS = 0.2


class FileBusyError(RuntimeError):
    """Raised when Windows keeps a file locked after retrying."""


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
