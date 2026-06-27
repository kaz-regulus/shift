from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask

from shift_planner.services.updater import (
    _canonical_manifest_payload,
    _safe_extract_update,
    stage_update,
)


def test_update_zip_rejects_path_traversal(tmp_path: Path) -> None:
    package = tmp_path / "malicious.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("../outside.txt", "blocked")
    with (
        zipfile.ZipFile(package) as archive,
        pytest.raises(ValueError, match="不正なパス"),
    ):
        _safe_extract_update(archive, tmp_path / "target")
    assert not (tmp_path / "outside.txt").exists()


def test_signed_update_is_staged(app: Flask, tmp_path: Path) -> None:
    with app.app_context():
        base_config = app.config["APP_CONFIG"]
        nas_root = tmp_path / "nas"
        app.config["APP_CONFIG"] = replace(base_config, nas_root=nas_root)
        release_root = nas_root / "ShiftPlannerRelease"
        release_root.mkdir(parents=True)
        package = release_root / "package.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("ShiftPlanner.exe", b"test-executable")
            archive.writestr("_internal/version.txt", "0.2.0")

        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key()
        (base_config.data_dir / "update-public-key.pem").write_bytes(
            public_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        manifest = {
            "version": "0.2.0",
            "package_sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
        }
        manifest["signature"] = base64.b64encode(
            private_key.sign(_canonical_manifest_payload(manifest))
        ).decode("ascii")
        (release_root / "manifest.json").write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )

        result = stage_update()
        assert result["success"] is True
        assert result["update_available"] is True
        staged = Path(result["staged_path"])
        assert (staged / "ShiftPlanner.exe").read_bytes() == b"test-executable"
