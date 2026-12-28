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


def test_public_release(app, tmp_path, monkeypatch):
    import shutil

    from scripts import release
    from shift_planner.services import updater

    monkeypatch.chdir(tmp_path)
    private = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "RELEASE_PUBLIC_KEY", base64.b64encode(private.public_key().public_bytes_raw()).decode()
    )
    monkeypatch.setenv(
        "RELEASE_SIGNING_KEY", base64.b64encode(private.private_bytes_raw()).decode()
    )
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "42")
    Path("shift_planner").mkdir()
    Path("shift_planner/__init__.py").write_text('APP_VERSION = "0.1.0"')
    release.main("prepare")
    root = Path("dist/ShiftPlanner")
    shutil.copytree("build/release-metadata", root / "app/_internal")
    (root / "ShiftPlanner.exe").write_bytes(b"launcher")
    (root / "app/ShiftPlannerApp.exe").write_bytes(b"app")
    release.main("package")
    release.main("sign")
    key = Path("build/release-metadata/release-public.pem")
    updater.verify_release_manifest(json.loads(Path("shift-v2.json").read_bytes()), key)
    assert not Path("package.zip").exists()
    assert not Path("manifest.json").exists()
    with zipfile.ZipFile("shift-v2.zip") as archive:
        assert "ShiftPlanner.exe" not in archive.namelist()
    # Exercise the legacy client against a legacy fixture, never the v2 payload.
    with zipfile.ZipFile("package.zip", "w") as archive:
        archive.writestr("ShiftPlanner.exe", b"app")
    manifest = {"version": "1.0.42", "package_sha256": hashlib.sha256(Path("package.zip").read_bytes()).hexdigest()}
    manifest["signature"] = base64.b64encode(private.sign(_canonical_manifest_payload(manifest))).decode()
    Path("manifest.json").write_text(json.dumps(manifest))
    tag = "v1.0.42"
    calls = []

    def download(endpoint, output, limit):
        calls.append(endpoint)
        if endpoint == "/latest":
            output.write_text(
                json.dumps(
                    {
                        "tag_name": tag,
                        "assets": [
                            {"name": "manifest.json", "id": 1},
                            {"name": "package.zip", "id": 2},
                        ],
                    }
                )
            )
        else:
            shutil.copy(output.name, output)

    monkeypatch.setattr(updater, "_download", download)
    folder = tmp_path / "downloads"
    folder.mkdir()
    with app.app_context():
        result = updater._github_update(folder, key)
        assert Path(result["staged_path"], "ShiftPlanner.exe").read_bytes() == b"app"
        assert calls == ["/latest", "/assets/1", "/assets/2"]
        Path("package.zip").write_bytes(b"modified")
        assert not updater._github_update(folder, key)["success"]
        tag = "v0.1.0"
        calls.clear()
        assert not updater._github_update(folder, key)["update_available"]
        assert calls == ["/latest"]


def test_windows_update_helper_runs_script(app, tmp_path, monkeypatch):
    import subprocess
    import sys

    from shift_planner.services.updater import schedule_staged_update

    install = tmp_path / "install"
    (install / "_internal").mkdir(parents=True)
    exe = install / "ShiftPlanner.exe"
    exe.touch()
    staged = app.config["APP_CONFIG"].data_dir / "updates" / "1.0.3"
    staged.mkdir(parents=True)
    (staged / exe.name).touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", 8, raising=False)
    options = {}
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: options.update(args=args, **kwargs))
    (install / "memo.txt").touch()
    with app.app_context():
        assert not schedule_staged_update(staged)["scheduled"]
        (staged / "_internal").mkdir()
        assert schedule_staged_update(staged)["scheduled"]
    assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
    args = options["args"]
    script = Path(args[args.index("-File") + 1]).read_text(encoding="utf-8")
    assert "$Target.previous" not in script
    assert "X-Shift-Ready" in script
    assert "Move-Part $old $Target" in script
    assert list(app.config["APP_CONFIG"].backup_dir.glob("shift-backup-*.zip"))


def test_asset_redirect_drops_token():
    import urllib.request

    from shift_planner.services.updater import RELEASE_API, _SecureRedirect

    req = urllib.request.Request(RELEASE_API)
    req.add_unredirected_header("Authorization", "Bearer dummy")
    redirect = _SecureRedirect()
    redirected = redirect.redirect_request(req, None, 302, "", {}, "https://example.org/zip")
    assert not redirected.has_header("Authorization")
    with pytest.raises(ValueError):
        redirect.redirect_request(req, None, 302, "", {}, "http://example.org/zip")
