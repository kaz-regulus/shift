from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from flask import current_app

from shift_planner.config import AppConfig

SYNC_DATA_DIR_NAME = "ShiftPlannerData"
SYNC_BACKUP_DIR_NAME = "ShiftPlannerBackups"


def sync_settings_payload(config: AppConfig | None = None) -> dict[str, Any]:
    config = config or current_app.config["APP_CONFIG"]
    nas_root = config.nas_root
    return {
        "configured": nas_root is not None,
        "nas_root": str(nas_root) if nas_root else None,
        "data_root": str(nas_root / SYNC_DATA_DIR_NAME) if nas_root else None,
        "backup_root": str(nas_root / SYNC_BACKUP_DIR_NAME) if nas_root else None,
    }


def _settings_path(config: AppConfig) -> Path:
    return config.data_dir / "settings.json"


def _read_settings(config: AppConfig) -> dict[str, Any]:
    path = _settings_path(config)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_settings(config: AppConfig, settings: dict[str, Any]) -> None:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    path = _settings_path(config)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def validate_nas_root(value: str) -> Path:
    if not value.strip():
        raise ValueError("NASフォルダを選択してください。")
    path = Path(value).expanduser()
    if path.name in {SYNC_DATA_DIR_NAME, SYNC_BACKUP_DIR_NAME}:
        raise ValueError(
            "ShiftPlannerData または ShiftPlannerBackups ではなく、その親フォルダを選択してください。"
        )
    if not path.exists():
        raise ValueError("選択したNASフォルダが存在しません。")
    if not path.is_dir():
        raise ValueError("選択したパスはフォルダではありません。")
    try:
        with tempfile.NamedTemporaryFile(
            dir=path,
            prefix=".shiftplanner-write-test-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            test_path = Path(handle.name)
            handle.write(b"ok")
        test_path.unlink(missing_ok=True)
    except OSError as error:
        raise ValueError(f"選択したNASフォルダへ書き込めません: {error}") from error
    return path.resolve()


def save_sync_settings(nas_root: str) -> dict[str, Any]:
    config: AppConfig = current_app.config["APP_CONFIG"]
    root = validate_nas_root(nas_root)
    settings = _read_settings(config)
    settings["nas_root"] = str(root)
    _write_settings(config, settings)
    updated = replace(config, nas_root=root)
    updated.ensure_directories()
    current_app.config["APP_CONFIG"] = updated
    return sync_settings_payload(updated)


def select_nas_root_folder() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("フォルダ選択ダイアログはWindows版でのみ使用できます。")
    script = r"""
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

[ComImport]
[Guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7")]
[ClassInterface(ClassInterfaceType.None)]
public class FileOpenDialog {}

[ComImport]
[Guid("42f85136-db7e-439c-85f1-e4075d135fc8")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IFileOpenDialog {
  [PreserveSig] int Show(IntPtr parent);
  void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
  void SetFileTypeIndex(uint iFileType);
  void GetFileTypeIndex(out uint piFileType);
  void Advise(IntPtr pfde, out uint pdwCookie);
  void Unadvise(uint dwCookie);
  void SetOptions(uint fos);
  void GetOptions(out uint pfos);
  void SetDefaultFolder(IntPtr psi);
  void SetFolder(IntPtr psi);
  void GetFolder(out IntPtr ppsi);
  void GetCurrentSelection(out IntPtr ppsi);
  void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
  void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
  void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
  void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
  void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
  void GetResult(out IntPtr ppsi);
  void AddPlace(IntPtr psi, int fdap);
  void SetDefaultExtension([MarshalAs(UnmanagedType.LPWStr)] string pszDefaultExtension);
  void Close(int hr);
  void SetClientGuid(ref Guid guid);
  void ClearClientData();
  void SetFilter(IntPtr pFilter);
  void GetResults(out IntPtr ppenum);
  void GetSelectedItems(out IntPtr ppsai);
}

public static class ShellItemPath {
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  private static extern void SHGetNameFromIDList(IntPtr pidl, uint sigdnName, out IntPtr ppszName);

  [DllImport("ole32.dll")]
  private static extern void CoTaskMemFree(IntPtr pv);

  public static string Get(IntPtr shellItem) {
    IntPtr pathPtr;
    SHGetNameFromIDList(shellItem, 0x80058000, out pathPtr);
    try {
      return Marshal.PtrToStringUni(pathPtr);
    } finally {
      CoTaskMemFree(pathPtr);
      Marshal.Release(shellItem);
    }
  }
}

public static class FolderPicker {
  private const uint FOS_PICKFOLDERS = 0x00000020;
  private const uint FOS_FORCEFILESYSTEM = 0x00000040;
  private const uint ERROR_CANCELLED = 0x800704C7;

  public static int Run(out string selectedPath, out string errorMessage) {
    selectedPath = "";
    errorMessage = "";
    IFileOpenDialog dialog = null;
    try {
      dialog = new FileOpenDialog() as IFileOpenDialog;
      if (dialog == null) {
        errorMessage = "IFileOpenDialog を作成できませんでした。";
        return 1;
      }
      uint options;
      dialog.GetOptions(out options);
      dialog.SetOptions(options | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM);
      dialog.SetTitle("NAS同期フォルダを選択してください");
      int result = dialog.Show(IntPtr.Zero);
      if ((uint)result == ERROR_CANCELLED) {
        return 2;
      }
      if (result != 0) {
        errorMessage = "フォルダ選択ダイアログでエラーが発生しました。HRESULT: 0x" + result.ToString("X8");
        return 1;
      }
      IntPtr item;
      dialog.GetResult(out item);
      selectedPath = ShellItemPath.Get(item);
      return string.IsNullOrWhiteSpace(selectedPath) ? 2 : 0;
    } catch (Exception ex) {
      errorMessage = ex.Message;
      return 1;
    } finally {
      if (dialog != null) {
        Marshal.ReleaseComObject(dialog);
      }
    }
  }
}
"@

[string]$selected = ""
[string]$errorMessage = ""
$result = [FolderPicker]::Run([ref]$selected, [ref]$errorMessage)
if ($result -eq 2) {
  exit 2
}
if ($result -ne 0) {
  [Console]::Error.Write($errorMessage)
  exit 1
}
if ($selected) {
  [Console]::Out.Write($selected)
  exit 0
}
exit 2
"""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except OSError as error:
        raise RuntimeError(f"フォルダ選択ダイアログを起動できません: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("フォルダ選択ダイアログがタイムアウトしました。") from error
    if result.returncode == 2:
        return {"canceled": True}
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(message or "フォルダ選択ダイアログでエラーが発生しました。")
    selected = result.stdout.strip()
    if not selected:
        return {"canceled": True}
    return {"canceled": False, "path": selected}
