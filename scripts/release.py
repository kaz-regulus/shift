"""GitHub Actions 用。鍵は Ed25519 の raw bytes を Base64 で渡す。"""

import base64
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def main(action):
    version = f"1.1.{int(os.environ['GITHUB_RUN_NUMBER'])}"
    channel = os.environ.get("SHIFT_BUILD_CHANNEL", "stable")
    if channel not in {"preview", "stable"}:
        raise ValueError(channel)
    metadata = Path(os.environ.get("SHIFT_BUILD_METADATA", "build/release-metadata"))
    info = {"version": version, "channel": channel}
    if action == "package":
        root = Path(os.environ.get("SHIFT_BUILD_DIST", "dist")) / "ShiftPlanner"
        if (
            not (root / "ShiftPlanner.exe").is_file()
            or not (root / "app/ShiftPlannerApp.exe").is_file()
            or (root / "app/_internal/release-public.pem").read_bytes() != (metadata / "release-public.pem").read_bytes()
            or json.loads((root / "app/_internal/build-info.json").read_bytes()) != info
        ):
            raise ValueError("配布物が不完全です")
        for path in root.rglob("*"):
            if "initial-settings" in path.parts or path.suffix.lower() in {
                ".db",
                ".sqlite",
                ".sqlite3",
                ".xlsx",
                ".xls",
                ".xlsm",
                ".log",
                ".csv",
                ".bak",
            }:
                raise ValueError("配布対象外ファイルがあります")
        shutil.make_archive("shift-v2", "zip", root / "app")
        shutil.make_archive("ShiftPlanner-install", "zip", root)
        return

    key = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(os.environ["RELEASE_PUBLIC_KEY"], validate=True)
    )
    if action == "prepare":
        from cryptography.hazmat.primitives import serialization

        metadata.mkdir(parents=True, exist_ok=True)
        (metadata / "release-public.pem").write_bytes(
            key.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        (metadata / "build-info.json").write_text(json.dumps(info), encoding="utf-8")
        return
    if action != "sign":
        raise ValueError(action)
    private = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(os.environ["RELEASE_SIGNING_KEY"], validate=True)
    )
    with Path("shift-v2.zip").open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {**info, "format": 2, "min_launcher": 1, "package_sha256": digest}
    with Path("ShiftPlanner-install.zip").open("rb") as stream:
        manifest["install_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    signature = private.sign(payload)
    key.verify(signature, payload)
    manifest["signature"] = base64.b64encode(signature).decode()
    Path("shift-v2.json").write_text(json.dumps(manifest), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
