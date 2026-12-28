"""署名済み本体更新の取得専用。切替やプロセス起動は行わない。"""

import errno
import hashlib
import json
import ntpath
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import zipfile
from pathlib import Path, PureWindowsPath
from typing import Any

from shift_planner import APP_VERSION, UPDATE_CHANNEL
from shift_planner.services import updater
from shift_planner.services.file_ops import safe_replace, safe_rmtree

MANIFEST = "shift-v2.json"
PACKAGE = "shift-v2.zip"
PREVIEW = "SHIFT_PREVIEW_RELEASE_DIR"
MAX_PACKAGE = 512 * 1024**2
MAX_EXPANDED = 2 * 1024**3
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_lock = threading.Lock()
State = dict[str, Any]


def _root(data_dir: Path) -> Path:
    return data_dir / "updates" / "v2"


def _initial() -> State:
    return {"status": "idle", "current_version": APP_VERSION, "channel": UPDATE_CHANNEL}


def get_update_status(data_dir: Path) -> State:
    try:
        state = json.loads((_root(data_dir) / "state.json").read_bytes())
        if not isinstance(state, dict) or not isinstance(state.get("status"), str):
            raise ValueError
        return state
    except FileNotFoundError:
        return _initial()
    except OSError, ValueError:
        return {**_initial(), "status": "failed", "error_code": "STATE_INVALID"}


def _save(root: Path, state: State) -> State:
    root.mkdir(parents=True, exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=root, delete=False)
    path = Path(out.name)
    try:
        with out as stream:
            stream.write(json.dumps(state, ensure_ascii=False).encode())
            stream.flush()
            os.fsync(stream.fileno())
        safe_replace(path, root / "state.json")
    finally:
        path.unlink(missing_ok=True)
    return state


def _preview_dir() -> Path:
    raw = os.environ.get(PREVIEW, str(Path(sys.executable).parent.parent / "preview-feed"))
    path = Path(raw)
    if not path.is_absolute() or PureWindowsPath(raw).drive.startswith("\\\\"):
        raise ValueError
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise ValueError
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or part.is_junction():
            raise ValueError
    if not path.is_dir():
        raise ValueError
    return path


def _fetch(source: Path | dict[str, int], destination: Path, limit: int) -> None:
    if isinstance(source, dict):
        asset = source[destination.name]
        if type(asset) is not int or asset <= 0:
            raise ValueError
        updater._download(f"/assets/{asset}", destination, limit)
        return
    path = source / destination.name
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise ValueError
    with path.open("rb") as stream, destination.open("xb") as out:
        while chunk := stream.read(256 * 1024):
            limit -= len(chunk)
            if limit < 0:
                raise ValueError
            out.write(chunk)


def _manifest(path: Path, channel: str) -> State:
    data = json.loads(path.read_bytes())
    updater.verify_release_manifest(data, Path(sys._MEIPASS) / "release-public.pem")
    if (
        type(data["format"]) is not int
        or data["format"] != 2
        or data["channel"] != channel
        or type(data["min_launcher"]) is not int
        or data["min_launcher"] < 1
        or not VERSION.fullmatch(data["version"])
        or not re.fullmatch("[0-9a-f]{64}", data["package_sha256"])
    ):
        raise ValueError
    return data


def _extract(package: Path, target: Path) -> None:
    with zipfile.ZipFile(package) as archive:
        entries = archive.infolist()
        size = sum(item.file_size for item in entries)
        if len(entries) > 30000 or size > MAX_EXPANDED:
            raise ValueError
        if shutil.disk_usage(package.parent).free < size + 64 * 1024**2:
            raise OSError(errno.ENOSPC, "展開用の空き容量が不足しています")
        seen = set()
        for item in entries:
            name = item.filename.removesuffix("/")
            parts = name.split("/")
            kind = stat.S_IFMT(item.external_attr >> 16)
            if (
                item.orig_filename != item.filename
                or "\\" in name
                or any(not p or p in (".", "..") or ntpath.isreserved(p) for p in parts)
                or name.casefold() in seen
                or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (name != "ShiftPlannerApp.exe" and parts[0] != "_internal")
            ):
                raise ValueError
            seen.add(name.casefold())
        if not any(i.filename.startswith("_internal/") and not i.is_dir() for i in entries):
            raise ValueError
        target.mkdir()
        updater._safe_extract_update(archive, target)
        exe = target / "ShiftPlannerApp.exe"
        if not exe.is_file() or not exe.stat().st_size:
            raise ValueError


def _cleanup(root: Path, keep: Path | None = None) -> None:
    # Only our own TemporaryDirectory names under the private v2 directory.
    for path in root.iterdir():
        if path == keep or not re.fullmatch(r"(?:stage-)?fetch-[a-z0-9_]{8}", path.name):
            continue
        try:
            if path.is_dir() and not path.is_symlink() and not path.is_junction():
                safe_rmtree(path, ignore_missing=True)
        except OSError, RuntimeError:
            continue


def _publish(work: Path, state: State) -> State:
    root = work.parent
    staged = root / ("stage-" + work.name)
    safe_replace(work, staged)
    result = _save(
        root, {**state, "status": "awaiting_approval", "staged_path": str(staged / "app")}
    )
    _cleanup(root, staged)
    return result


def verify_staged(data_dir: Path) -> State:
    """Return fresh verified staging metadata or raise; does not grant approval."""
    with _lock:
        root = _root(data_dir)
        state = get_update_status(data_dir)
        if (
            state["status"] != "awaiting_approval"
            or UPDATE_CHANNEL not in ("stable", "preview")
            or state.get("channel") != UPDATE_CHANNEL
            or state.get("current_version") != APP_VERSION
        ):
            raise ValueError("適用可能な更新がありません")
        try:
            stage = Path(state["staged_path"]).parent
            if (
                stage.parent != root
                or not re.fullmatch(r"stage-fetch-[a-z0-9_]{8}", stage.name)
                or stage.is_symlink()
                or stage.is_junction()
            ):
                raise ValueError
            # Never trust previously extracted files, even when the ZIP is still valid.
            with tempfile.TemporaryDirectory(dir=root, prefix="fetch-") as tmp:
                work = Path(tmp)
                _fetch(stage, work / MANIFEST, 65536)
                manifest = _manifest(work / MANIFEST, UPDATE_CHANNEL)
                if (
                    manifest["version"] != state["version"]
                    or manifest["min_launcher"] != 1
                    or manifest["package_sha256"] != state["package_sha256"]
                    or updater._version_key(manifest["version"])
                    <= updater._version_key(APP_VERSION)
                ):
                    raise ValueError
                _fetch(stage, work / PACKAGE, MAX_PACKAGE)
                with (work / PACKAGE).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != state["package_sha256"]:
                        raise ValueError
                _extract(work / PACKAGE, work / "app")
                return _publish(work, state)
        except Exception as error:
            state.pop("staged_path", None)
            _save(root, {**state, "status": "failed", "error_code": "REVERIFY_FAILED"})
            raise ValueError("更新ファイルの再検証に失敗しました") from error


def _check(data_dir: Path, retry: bool) -> State:
    root = _root(data_dir)
    previous = get_update_status(data_dir)
    state = _initial()
    if previous["status"] not in {
        "idle",
        "up_to_date",
        "failed",
        "checking",
        "downloading",
        "verifying",
        "awaiting_approval",
    }:
        return previous
    if UPDATE_CHANNEL not in ("stable", "preview"):
        return {**state, "status": "disabled"}
    same_build = (
        previous.get("channel") == UPDATE_CHANNEL and previous.get("current_version") == APP_VERSION
    )
    if previous["status"] in {"failed", "awaiting_approval"} and not retry and same_build:
        return previous
    code = "CHECK_FAILED"
    try:
        _save(root, {**state, "status": "checking"})
        _cleanup(
            root, Path(previous["staged_path"]).parent if previous.get("staged_path") else None
        )
        with tempfile.TemporaryDirectory(dir=root, prefix="fetch-") as tmp:
            work = Path(tmp)
            tag = None
            source: Path | dict[str, int]
            if state["channel"] == "preview":
                source = _preview_dir()
            else:
                updater._download("/latest", work / "latest.json", 2_000_000)
                latest = json.loads((work / "latest.json").read_bytes())
                tag = latest["tag_name"]
                if not tag.startswith("v") or not VERSION.fullmatch(tag[1:]):
                    raise ValueError
                if updater._version_key(tag) <= updater._version_key(APP_VERSION):
                    return _save(root, {**state, "status": "up_to_date"})
                source = {asset["name"]: asset["id"] for asset in latest["assets"]}
            code = "MANIFEST_INVALID"
            _fetch(source, work / MANIFEST, 65536)
            manifest = _manifest(work / MANIFEST, state["channel"])
            version = manifest["version"]
            if tag is not None and tag != "v" + version:
                raise ValueError
            if updater._version_key(version) <= updater._version_key(APP_VERSION):
                return _save(root, {**state, "status": "up_to_date"})
            digest = manifest["package_sha256"]
            state.update(version=version, package_sha256=digest)
            if manifest["min_launcher"] > 1:
                return _save(
                    root,
                    {
                        **state,
                        "status": "failed",
                        "error_code": "LAUNCHER_REQUIRED",
                        "error": "新しいランチャーへの手動移行が必要です。",
                    },
                )
            code = "DOWNLOAD_FAILED"
            _save(root, {**state, "status": "downloading"})
            _fetch(source, work / PACKAGE, MAX_PACKAGE)
            _save(root, {**state, "status": "verifying"})
            code = "HASH_MISMATCH"
            with (work / PACKAGE).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError
            code = "EXTRACTION_FAILED"
            _extract(work / PACKAGE, work / "app")
            return _publish(work, state)
    except Exception as error:
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            code = "NO_SPACE"
        # Never expose local paths, URLs or response bodies in persisted status.
        failed = {**state, "status": "failed", "error_code": code}
        try:
            return _save(root, failed)
        except Exception:
            return {**state, "status": "failed", "error_code": "STATE_WRITE_FAILED"}


def check_for_updates(data_dir: Path, *, retry: bool = False) -> State:
    if not _lock.acquire(blocking=False):
        return get_update_status(data_dir)
    try:
        return _check(data_dir, retry)
    finally:
        _lock.release()


def start_update_check(data_dir: Path, *, retry: bool = False) -> threading.Thread:
    thread = threading.Thread(
        target=check_for_updates,
        args=(data_dir,),
        kwargs={"retry": retry},
        daemon=True,
        name="update-check",
    )
    thread.start()
    return thread
