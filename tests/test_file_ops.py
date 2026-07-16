from __future__ import annotations

from pathlib import Path

import pytest

from shift_planner.services.file_ops import FileBusyError, retry_file_operation


class LockedPermissionError(PermissionError):
    winerror = 32


def test_retry_file_operation_succeeds_after_temporary_lock(monkeypatch) -> None:
    monkeypatch.setattr("shift_planner.services.file_ops.time.sleep", lambda _: None)
    calls = 0

    def flaky_operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise LockedPermissionError("locked")
        return "ok"

    result = retry_file_operation(
        "コピー",
        Path("current.zip"),
        flaky_operation,
        attempts=3,
        delay_seconds=0,
    )

    assert result == "ok"
    assert calls == 3


def test_retry_file_operation_raises_friendly_error_after_retries(monkeypatch) -> None:
    monkeypatch.setattr("shift_planner.services.file_ops.time.sleep", lambda _: None)

    def locked_operation() -> None:
        raise LockedPermissionError("locked")

    with pytest.raises(FileBusyError) as error:
        retry_file_operation(
            "削除",
            Path("shift_planner.db-wal"),
            locked_operation,
            attempts=2,
            delay_seconds=0,
        )

    message = str(error.value)
    assert "別のプロセスが使用中" in message
    assert "削除できません" in message
    assert "shift_planner.db-wal" in message
    assert "WinError" not in message
