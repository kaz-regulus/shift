from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from flask import current_app

from shift_planner import APP_VERSION
from shift_planner.services.file_ops import safe_replace, safe_rmtree


def _canonical_manifest_payload(manifest: dict[str, Any]) -> bytes:
    unsigned = {key: value for key, value in manifest.items() if key != "signature"}
    return json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def verify_release_manifest(manifest: dict[str, Any], public_key_path: Path) -> None:
    signature = manifest.get("signature")
    if not signature:
        raise ValueError("更新マニフェストに署名がありません")
    public_key = serialization.load_pem_public_key(public_key_path.read_bytes())
    if not isinstance(public_key, Ed25519PublicKey):
        raise ValueError("更新公開鍵がEd25519ではありません")
    public_key.verify(base64.b64decode(signature), _canonical_manifest_payload(manifest))


def _version_key(value: str) -> tuple[int, ...]:
    numbers = tuple(int(item) for item in re.findall(r"\d+", value))
    if not numbers:
        raise ValueError(f"更新バージョンが不正です: {value}")
    return numbers


def _safe_extract_update(archive: zipfile.ZipFile, destination: Path) -> None:
    root = destination.resolve()
    for item in archive.infolist():
        if stat.S_IFMT(item.external_attr >> 16) == stat.S_IFLNK:
            raise ValueError("更新ZIPにシンボリックリンクを含めることはできません")
        target = (root / item.filename).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"更新ZIPに不正なパスが含まれています: {item.filename}")
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(item) as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)


RELEASE_API = "https://api.github.com/repos/kaz-regulus/shift/releases"


class _SecureRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("安全でない更新先です")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(endpoint: str, output: Path, limit: int) -> None:
    request = urllib.request.Request(RELEASE_API + endpoint)
    request.add_header(
        "Accept",
        "application/vnd.github+json" if endpoint == "/latest" else "application/octet-stream",
    )
    with (
        urllib.request.build_opener(_SecureRedirect()).open(
            request, timeout=15 if limit > 2_000_000 else 4
        ) as response,
        output.open("wb") as stream,
    ):
        while chunk := response.read(256 * 1024):
            limit -= len(chunk)
            if limit < 0:
                raise ValueError("更新ファイルが大きすぎます")
            stream.write(chunk)


def _github_update(root: Path, key: Path) -> dict[str, Any]:
    _download("/latest", root / "latest.json", 2_000_000)
    release = json.loads((root / "latest.json").read_bytes())
    tag = release["tag_name"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("配布タグが不正です")
    if _version_key(tag) <= _version_key(APP_VERSION):
        return {"success": True, "update_available": False, "current_version": APP_VERSION}
    assets = {item["name"]: f"/assets/{int(item['id'])}" for item in release["assets"]}
    _download(assets["manifest.json"], root / "manifest.json", 65536)
    manifest = json.loads((root / "manifest.json").read_bytes())
    verify_release_manifest(manifest, key)
    if tag != "v" + manifest["version"]:
        raise ValueError("配布タグと署名済みバージョンが一致しません")
    _download(assets["package.zip"], root / "package.zip", 512 * 1024**2)
    return _stage(root, key)


def stage_update() -> dict[str, Any]:
    config = current_app.config["APP_CONFIG"]
    if getattr(sys, "frozen", False):
        key = Path(sys._MEIPASS) / "release-public.pem"
        if key.is_file():
            with tempfile.TemporaryDirectory(dir=config.data_dir) as directory:
                return _github_update(Path(directory), key)
    if not config.nas_root:
        return {"success": False, "error": "NAS保存先が設定されていません"}
    return _stage(
        config.nas_root / "ShiftPlannerRelease", config.data_dir / "update-public-key.pem"
    )


def _stage(release_root: Path, public_key_path: Path) -> dict[str, Any]:
    config = current_app.config["APP_CONFIG"]
    manifest_path = release_root / "manifest.json"
    package_path = release_root / "package.zip"
    if not manifest_path.exists() or not package_path.exists():
        return {"success": False, "error": "更新パッケージがありません"}
    if not public_key_path.exists():
        return {"success": False, "error": "更新公開鍵が登録されていません"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    verify_release_manifest(manifest, public_key_path)
    version = str(manifest.get("version", ""))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("更新バージョンが不正です")
    if _version_key(version) <= _version_key(APP_VERSION):
        return {
            "success": True,
            "update_available": False,
            "version": version,
            "current_version": APP_VERSION,
        }
    with package_path.open("rb") as package:
        package_sha = hashlib.file_digest(package, "sha256").hexdigest()
    if package_sha != manifest.get("package_sha256"):
        return {"success": False, "error": "更新パッケージのチェックサムが一致しません"}
    target = config.data_dir / "updates" / version
    temporary = target.with_name(f".{target.name}.tmp")
    safe_rmtree(temporary, ignore_missing=True)
    temporary.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(package_path) as archive:
        _safe_extract_update(archive, temporary)
    if not (temporary / "ShiftPlanner.exe").is_file():
        raise ValueError("更新パッケージ直下にShiftPlanner.exeがありません")
    safe_rmtree(target, ignore_missing=True)
    safe_replace(temporary, target)
    return {
        "success": True,
        "update_available": True,
        "version": version,
        "current_version": APP_VERSION,
        "staged_path": str(target),
    }


def schedule_staged_update(staged_path: Path) -> dict[str, Any]:
    if not getattr(sys, "frozen", False):
        return {"success": True, "scheduled": False, "reason": "development-mode"}
    config = current_app.config["APP_CONFIG"]
    source = staged_path.resolve()
    updates_root = (config.data_dir / "updates").resolve()
    if updates_root not in source.parents or not (source / "ShiftPlanner.exe").is_file():
        return {"success": False, "scheduled": False, "error": "更新元パスが不正です"}
    executable = Path(sys.executable).resolve()
    target = executable.parent
    if (
        target.parent == target
        or not executable.is_file()
        or not (target / "_internal").is_dir()
        or target in source.parents
        or {p.name for p in target.iterdir()} != {"_internal", "ShiftPlanner.exe"}
    ):
        return {"success": False, "scheduled": False, "error": "インストール先が不正です"}

    helper_dir = config.data_dir / "updates"
    helper_dir.mkdir(parents=True, exist_ok=True)
    script_path = helper_dir / "apply-update.ps1"
    log_path = helper_dir / "apply-update.log"
    script_path.write_text(
        """param(
  [int]$ParentPid,
  [string]$Source,
  [string]$Target,
  [string]$ExecutableName,
  [string]$LogPath
)
$ErrorActionPreference = "Stop"
$backup = "$Target.previous.$ParentPid"
$temporary = "$Target.updating.$ParentPid"
$moved = $false
function Invoke-WithRetry([scriptblock]$Action) {
  $lastError = $null
  for ($i = 0; $i -lt 6; $i++) {
    try {
      & $Action
      return
    } catch {
      $lastError = $_
      Start-Sleep -Milliseconds (200 * ($i + 1))
    }
  }
  throw $lastError
}
try {
  Wait-Process -Id $ParentPid -ErrorAction SilentlyContinue
  if ((Test-Path -LiteralPath $temporary) -or (Test-Path -LiteralPath $backup)) { throw "Update destination occupied" }
  Invoke-WithRetry { New-Item -ItemType Directory -Path $temporary | Out-Null }
  Invoke-WithRetry { Get-ChildItem -LiteralPath $Source -Force | Copy-Item -Destination $temporary -Recurse -Force }
  Invoke-WithRetry { Move-Item -LiteralPath $Target -Destination $backup }
  $moved = $true
  Invoke-WithRetry { Move-Item -LiteralPath $temporary -Destination $Target }
  Start-Process -FilePath (Join-Path $Target $ExecutableName) -WindowStyle Hidden
  "Update applied: $(Get-Date -Format o)" | Set-Content -LiteralPath $LogPath -Encoding UTF8 -ErrorAction SilentlyContinue
} catch {
  $_ | Out-String | Set-Content -LiteralPath $LogPath -Encoding UTF8
  if ($moved) {
    if (Test-Path -LiteralPath $Target) { Move-Item -LiteralPath $Target -Destination "$temporary.failed" }
    Invoke-WithRetry { Move-Item -LiteralPath $backup -Destination $Target }
  }
  $env:SHIFT_SKIP_UPDATE = "1"
  Start-Process -FilePath (Join-Path $Target $ExecutableName) -WindowStyle Hidden
  exit 1
}
""",
        encoding="utf-8",
    )
    # Windows PowerShell can exit before running the script with DETACHED_PROCESS.
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-ParentPid",
            str(os.getpid()),
            "-Source",
            str(source),
            "-Target",
            str(target),
            "-ExecutableName",
            executable.name,
            "-LogPath",
            str(log_path),
        ],
        close_fds=True,
        cwd=helper_dir,
        creationflags=creation_flags,
    )
    return {"success": True, "scheduled": True, "target": str(target)}
