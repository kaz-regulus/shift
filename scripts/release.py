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
    version = f"1.0.{int(os.environ['GITHUB_RUN_NUMBER'])}"
    if action == "package":
        root = Path("dist/ShiftPlanner")
        if (
            not (root / "ShiftPlanner.exe").is_file()
            or not (root / "_internal/release-public.pem").is_file()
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
        shutil.make_archive("package", "zip", root)
        return

    key = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(os.environ["RELEASE_PUBLIC_KEY"], validate=True)
    )
    if action == "prepare":
        from cryptography.hazmat.primitives import serialization

        Path("release-public.pem").write_bytes(
            key.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        source = Path("shift_planner/__init__.py")
        code = source.read_text(encoding="utf-8")
        original = 'APP_VERSION = "0.1.0"'
        if code.count(original) != 1:
            raise ValueError("バージョン定義を確認してください")
        source.write_text(code.replace(original, f'APP_VERSION = "{version}"'), encoding="utf-8")
        return
    if action != "sign":
        raise ValueError(action)
    private = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(os.environ["RELEASE_SIGNING_KEY"], validate=True)
    )
    with Path("package.zip").open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {"version": version, "package_sha256": digest}
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    signature = private.sign(payload)
    key.verify(signature, payload)
    manifest["signature"] = base64.b64encode(signature).decode()
    Path("manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
