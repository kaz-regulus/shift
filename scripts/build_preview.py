"""Build an isolated pair without publishing or storing a private signing key."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import release


def main():
    project = Path(__file__).resolve().parents[1]
    os.chdir(project)
    dist = project / "dist-maintenance"
    dist.mkdir(exist_ok=True)
    key = Ed25519PrivateKey.generate()
    os.environ.update(
        SHIFT_BUILD_CHANNEL="preview", GITHUB_RUN_NUMBER="0",
        SHIFT_BUILD_DIST=str(dist), SHIFT_BUILD_METADATA=str(dist / "metadata"),
        RELEASE_PUBLIC_KEY=base64.b64encode(key.public_key().public_bytes_raw()).decode(),
    )
    release.main("prepare")
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                    "--distpath", str(dist), "--workpath", "build-maintenance",
                    "shift_planner.spec"], check=True)
    os.chdir(dist)
    app = dist / "ShiftPlanner/app"
    info = app / "_internal/build-info.json"
    original = info.read_bytes()
    try:
        os.environ["GITHUB_RUN_NUMBER"] = "1"
        release.main("prepare")
        info.write_bytes((dist / "metadata/build-info.json").read_bytes())
        release.main("package")
        os.environ["RELEASE_SIGNING_KEY"] = base64.b64encode(key.private_bytes_raw()).decode()
        release.main("sign")
    finally:
        info.write_bytes(original)
        os.environ.pop("RELEASE_SIGNING_KEY", None)
    feed = dist / "ShiftPlanner/preview-feed"
    feed.mkdir()
    for file in ["shift-v2.json", "shift-v2.zip"]:
        shutil.copy2(file, feed)
    shutil.make_archive("ShiftPlanner-preview", "zip", dist / "ShiftPlanner")
    print("Preview ready:", json.loads(original), dist / "ShiftPlanner-preview.zip")


if __name__ == "__main__":
    main()
