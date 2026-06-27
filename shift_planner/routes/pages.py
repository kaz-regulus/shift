from __future__ import annotations

from pathlib import Path

from flask import Blueprint, current_app, render_template

pages = Blueprint("pages", __name__)


@pages.get("/")
def index() -> str:
    static_root = Path(current_app.static_folder or "")
    assets = [static_root / "build" / "app.css", static_root / "build" / "app.js"]
    asset_version = str(max((path.stat().st_mtime_ns for path in assets if path.exists()), default=0))
    return render_template("index.html", asset_version=asset_version)
