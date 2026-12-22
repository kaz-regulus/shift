# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

project_root = Path(SPECPATH)
datas = [
    (str(project_root / "shift_planner" / "templates"), "shift_planner/templates"),
    (str(project_root / "shift_planner" / "static"), "shift_planner/static"),
    (str(project_root / "shift_planner" / "migrations"), "shift_planner/migrations"),
    (str(project_root / "alembic.ini"), "."),
]
initial_settings_dir = project_root / "initial-settings"
release_key = project_root / "release-public.pem"
if release_key.exists():
    datas.append((str(release_key), "."))
elif initial_settings_dir.exists():
    datas.append((str(initial_settings_dir), "initial-settings"))
datas += collect_data_files("ortools")
binaries = collect_dynamic_libs("ortools")
hiddenimports = [
    "alembic.ddl.sqlite",
    "alembic.operations",
    "alembic.runtime.migration",
    "ortools.sat.python.cp_model_helper",
]

a = Analysis(
    ["shift_planner/__main__.py"],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "playwright"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ShiftPlanner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=str(project_root / "shift_planner" / "static" / "icons" / "app.ico"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    name="ShiftPlanner",
)
