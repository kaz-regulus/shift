# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

project_root = Path(SPECPATH)
datas = [
    (str(project_root / "shift_planner" / "templates"), "shift_planner/templates"),
    (str(project_root / "shift_planner" / "static"), "shift_planner/static"),
    (str(project_root / "shift_planner" / "migrations"), "shift_planner/migrations"),
    (str(project_root / "alembic.ini"), "."),
]
metadata = Path(os.environ.get("SHIFT_BUILD_METADATA", "build/release-metadata")).resolve()
shared = [(str(metadata / file), ".") for file in ("release-public.pem", "build-info.json")]
datas += shared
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
    name="ShiftPlannerApp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=str(project_root / "shift_planner" / "static" / "icons" / "app.ico"),
)
bootstrap = Analysis(["standalone_launcher.py"], pathex=[str(project_root)],
                     datas=shared, excludes=["pytest", "playwright"])
launcher = EXE(
    PYZ(bootstrap.pure), bootstrap.scripts, bootstrap.binaries, bootstrap.datas, [],
    name="ShiftPlanner", console=False, upx=False,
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
root = Path(coll.name)
(root / "app").mkdir()
for item in ("ShiftPlannerApp.exe", "_internal"):
    (root / item).rename(root / "app" / item)
Path(launcher.name).rename(root / "ShiftPlanner.exe")
