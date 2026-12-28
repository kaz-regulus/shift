"""Verified local backups and opt-in shared NAS history retention."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import zipfile
import zlib
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from flask import current_app

from shift_planner.services.backup import inspect_backup
from shift_planner.services.file_ops import FileBusyError, exclusive_file, require_local_path

DEFAULTS = {"latest": 10, "daily": 30, "monthly": 24, "updates": 3, "pulls": 10, "history_days": 90}
LIMITS = {"latest": 1000, "daily": 3650, "monthly": 120, "updates": 100, "pulls": 100, "history_days": 3650}
PURPOSES = {"before-update": "updates", "before-restore": "pulls", "before-pull": "pulls"}
SETTINGS = "retention.json"
STAMP = "%Y%m%d-%H%M%S-%f"
LOCAL_REASONS = {
    "application-exit", "application-exit-browser-closed",
    "application-exit-browser-orphan-timeout", "nas-sync",
}


class RetentionConflict(ValueError):
    """The settings or the deletion preview are stale."""


@dataclass(frozen=True)
class _Entry:
    path: Path
    created: datetime
    identity: tuple[int, int, int]
    digest: str
    purpose: str | None
    version: str


def _identity(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("通常ファイルではありません")
    return info.st_ino, info.st_size, info.st_mtime_ns


def _plan(directory: Path, policy: dict, *, shared: bool) -> list[_Entry]:
    prefix = "current-" if shared else "shift-backup-"
    reasons = {"nas-sync"} if shared else LOCAL_REASONS.union(PURPOSES)
    cutoff = datetime.now() - timedelta(days=policy["history_days"])
    entries = []
    if directory.is_symlink() or directory.is_junction():
        raise OSError("履歴フォルダのリンクは整理できません")
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return []
    for path in paths:
        if not path.name.startswith(prefix) or path.suffix != ".zip":
            continue
        try:
            stamp = datetime.strptime(path.stem.removeprefix(prefix), STAMP)
            if path.name != f"{prefix}{stamp.strftime(STAMP)}.zip":
                continue
            identity = _identity(path)
            if path.with_suffix(".zip.protected").exists():
                continue
            with zipfile.ZipFile(path) as archive:
                if sorted(archive.namelist()) != ["manifest.json", "shift_planner.db"]:
                    continue
                manifest = json.loads(archive.read("manifest.json"))
                if (manifest["reason"] not in reasons or not isinstance(manifest["app_version"], str)
                        or not manifest["app_version"].strip()
                        or manifest["integrity_checked"] is not True
                        or manifest["database_size"] != archive.getinfo("shift_planner.db").file_size):
                    continue
                created = datetime.fromisoformat(manifest["created_at"])
                if created.tzinfo or (not shared and stamp != created):
                    continue
            # inspect_backup extracts to a local temporary DB, never opens SQLite on NAS.
            if inspect_backup(path) == manifest and identity == _identity(path):
                entries.append(_Entry(path, stamp, identity, manifest["database_sha256"],
                                      PURPOSES.get(manifest["reason"]), manifest["app_version"]))
        except (KeyError, TypeError, ValueError, RuntimeError, zipfile.BadZipFile,
                sqlite3.Error, zlib.error, EOFError, OverflowError):
            continue

    days, months = set(), set()
    versions = set()
    pulls = 0
    remove = []
    for index, entry in enumerate(sorted(entries, key=lambda item: item.created, reverse=True)):
        day = entry.created.date()
        if shared:
            if index and entry.created < cutoff:
                remove.append(entry)
            continue
        month = (day.year, day.month)
        keep_day = day not in days and len(days) < policy["daily"]
        keep_month = month not in months and len(months) < policy["monthly"]
        days.add(day)
        months.add(month)
        keep_purpose = False
        if entry.purpose == "updates":
            keep_purpose = entry.version not in versions and len(versions) < policy["updates"]
            versions.add(entry.version)
        elif entry.purpose == "pulls":
            pulls += 1
            keep_purpose = pulls <= policy["pulls"]
        if not (keep_day or keep_month or keep_purpose or index < policy["latest"]):
            remove.append(entry)
    return remove


def _delete(entries: list[_Entry]) -> int:
    deleted = 0
    for entry in entries:
        try:
            if (_identity(entry.path) != entry.identity
                    or entry.path.with_suffix(".zip.protected").exists()):
                break
            entry.path.unlink()
            deleted += 1
        except (OSError, ValueError):
            break
    return deleted


def prune_local_backups(directory: Path) -> None:
    with suppress(OSError, ValueError):
        root = _root("local")
        if directory != _directory(root, "local"):
            return
        with _exclusive(root, "local"):
            settings = _read(root)
            plan = _plan(directory, settings, shared=False)
            if _read(root) == settings:
                _delete(plan)


def _root(scope: str) -> Path:
    config = current_app.config["APP_CONFIG"]
    if scope == "local":
        require_local_path(config.data_dir)
        return config.data_dir
    if scope != "shared":
        raise ValueError("保持設定の対象が不正です")
    nas = config.nas_root
    if not nas or not nas.is_dir():
        raise OSError("NASに接続できません")
    root = nas / "ShiftPlannerData"
    if root.is_symlink() or root.is_junction():
        raise OSError("共有データフォルダのリンクは使用できません")
    return root


def _directory(root: Path, scope: str) -> Path:
    if scope == "shared":
        return root / "history"
    directory = current_app.config["APP_CONFIG"].backup_dir
    require_local_path(directory)
    return directory


def _policy(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("保持設定が不正です")
    for key, limit in LIMITS.items():
        if type(data.get(key)) is not int or not 1 <= data[key] <= limit:
            raise ValueError(f"{key} は1～{limit}の整数を指定してください")
    return {key: data[key] for key in DEFAULTS}


def _read(root: Path) -> dict:
    path = root / SETTINGS
    try:
        _identity(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {**DEFAULTS, "revision": "initial"}
    policy = _policy(data)
    revision = data.get("revision")
    if not isinstance(revision, str) or not revision or revision == "initial":
        raise ValueError("保持設定の版が不正です")
    return {**policy, "revision": revision}


@contextmanager
def _exclusive(root: Path, scope: str, *, allow_nested: bool = False):
    from shift_planner.services.nas_sync import _owner, _sync_guard, _verify_owner

    try:
        if scope == "local":
            with exclusive_file(root / ".retention.lock"):
                yield lambda: None
        elif allow_nested and _owner.get(None) is not None:
            _verify_owner()
            yield _verify_owner
        else:
            with _sync_guard(root, "retention"):
                yield _verify_owner
    except FileBusyError as exc:
        raise RetentionConflict("他の処理が進行中です。再確認してください") from exc


def _summary(entries: list[_Entry]) -> dict:
    return {"delete_count": len(entries), "delete_bytes": sum(e.identity[1] for e in entries)}


def get_retention_settings(scope: str = "local") -> dict:
    root = _root(scope)
    settings = _read(root)
    plan = []
    if scope == "local" or settings["revision"] != "initial":
        plan = _plan(_directory(root, scope), settings, shared=scope == "shared")
    return {**settings, "scope": scope, **_summary(plan)}


def put_retention_settings(payload: dict) -> dict:
    policy = _policy(payload)
    scope = payload.get("scope", "local")
    root = _root(scope)
    root.mkdir(exist_ok=True)
    with _exclusive(root, scope) as verify:
        previous = _read(root)
        if payload.get("revision") != previous["revision"]:
            raise RetentionConflict("保持設定が変更されました。再読込してください")
        plan = _plan(_directory(root, scope), policy, shared=scope == "shared")
        snapshot = [scope, str(root), previous, policy, [
            (e.path.name, e.identity, e.digest) for e in plan
        ]]
        token = hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()
        result = {**policy, "scope": scope, "revision": previous["revision"], **_summary(plan)}
        if "preview_token" not in payload:
            return {**result, "preview_token": token, "saved": False}
        if payload["preview_token"] != token or _read(root) != previous:
            raise RetentionConflict("削除予定が変更されました。再確認してください")
        settings = {**policy, "revision": uuid4().hex}
        temporary = root / f".{settings['revision']}.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(settings, stream)
            verify()
            temporary.replace(root / SETTINGS)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        verify()
        return {**result, **settings, "saved": True, "deleted_count": _delete(plan)}


def prune_nas_history(history_dir: Path) -> int:
    """Called after a successful push while the caller holds the NAS sync lock."""
    try:
        root = _root("shared")
        if history_dir != root / "history":
            return 0
        with _exclusive(root, "shared", allow_nested=True) as verify:
            settings = _read(root)
            if settings["revision"] == "initial":
                return 0
            plan = _plan(history_dir, settings, shared=True)
            if _read(root) == settings:
                verify()
                return _delete(plan)
    except (OSError, ValueError):
        pass
    return 0
