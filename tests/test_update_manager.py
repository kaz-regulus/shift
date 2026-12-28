import base64
import hashlib
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from shift_planner.services import update_manager as manager


@pytest.fixture
def feed(tmp_path, monkeypatch):
    folder = tmp_path / "install" / "preview-feed"
    folder.mkdir(parents=True)
    key = Ed25519PrivateKey.generate()

    (tmp_path / "release-public.pem").write_bytes(
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(sys, "executable", str(folder.parent / "app" / "ShiftPlannerApp.exe"))
    monkeypatch.setattr(manager, "APP_VERSION", "1.0.0")
    monkeypatch.setattr(manager, "UPDATE_CHANNEL", "preview")
    monkeypatch.setenv(manager.PREVIEW, str(folder))
    monkeypatch.setattr(manager.updater, "_download", lambda *_: pytest.fail("外部通信"))

    def build(extra=None, **fields):
        package = folder / manager.PACKAGE
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("ShiftPlannerApp.exe", b"test")
            archive.writestr("_internal/test.dll", b"lib")
            if extra is not None:
                archive.writestr(extra, b"unexpected")
        manifest = {
            "version": "1.0.1",
            "format": 2,
            "min_launcher": 1,
            "channel": "preview",
            "package_sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
            **fields,
        }
        payload = manager.updater._canonical_manifest_payload(manifest)
        manifest["signature"] = base64.b64encode(key.sign(payload)).decode()
        (folder / manager.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
        return folder

    return build


def test_default_preview_background(tmp_path, feed, monkeypatch):
    feed()
    monkeypatch.delenv(manager.PREVIEW)
    manager.start_update_check(tmp_path).join(5)
    result = manager.get_update_status(tmp_path)
    assert result["status"] == "awaiting_approval"
    path = Path(result["staged_path"])
    assert (path / "ShiftPlannerApp.exe").read_bytes() == b"test"
    assert (path / "_internal/test.dll").read_bytes() == b"lib"
    assert manager.check_for_updates(tmp_path) == result


@pytest.mark.parametrize(
    "fields",
    [
        {"format": 1},
        {"min_launcher": True},
        {"channel": "stable"},
        {"version": "../1.0.1"},
    ],
)
def test_invalid_manifest(tmp_path, feed, fields):
    feed(**fields)
    assert manager.check_for_updates(tmp_path)["error_code"] == "MANIFEST_INVALID"


def test_signature_and_retry(tmp_path, feed):
    path = feed() / manager.MANIFEST
    path.write_bytes(path.read_bytes().replace(b"1.0.1", b"1.0.2"))
    result = manager.check_for_updates(tmp_path)
    assert result["error_code"] == "MANIFEST_INVALID"
    feed()
    assert manager.check_for_updates(tmp_path) == result
    assert manager.check_for_updates(tmp_path, retry=True)["status"] == "awaiting_approval"


def test_corrupt_package(tmp_path, feed):
    (feed() / manager.PACKAGE).write_bytes(b"incomplete")
    assert manager.check_for_updates(tmp_path)["error_code"] == "HASH_MISMATCH"


def test_launcher_required(tmp_path, feed):
    (feed(min_launcher=2) / manager.PACKAGE).unlink()
    assert manager.check_for_updates(tmp_path)["error_code"] == "LAUNCHER_REQUIRED"


@pytest.mark.parametrize(
    "extra",
    [
        "_internal/../../escape",
        "_internal/test:stream",
        "_internal/CON",
        "_internal/TEST.dll",
        "ShiftPlanner.exe",
        "_internal/dir./app",
    ],
)
def test_unsafe_zip(tmp_path, feed, extra):
    feed(extra)
    assert manager.check_for_updates(tmp_path)["error_code"] == "EXTRACTION_FAILED"
    assert not list(tmp_path.rglob("stage-*"))


@pytest.mark.parametrize("value", ["", "relative", "//server/share"])
def test_preview_local_only(tmp_path, feed, monkeypatch, value):
    feed()
    monkeypatch.setenv(manager.PREVIEW, value)
    assert manager.check_for_updates(tmp_path)["status"] == "failed"


def test_stable_latest(tmp_path, feed, monkeypatch):
    folder = feed(channel="stable")
    monkeypatch.setattr(manager, "UPDATE_CHANNEL", "stable")
    calls = []

    def download(endpoint, path, limit):
        calls.append(endpoint)
        if endpoint == "/latest":
            path.write_text(
                json.dumps(
                    {
                        "tag_name": "v1.0.1",
                        "assets": [
                            {"id": 1, "name": manager.MANIFEST},
                            {"id": 2, "name": manager.PACKAGE},
                        ],
                    }
                ),
                encoding="utf-8",
            )
        else:
            path.write_bytes((folder / path.name).read_bytes())

    monkeypatch.setattr(manager.updater, "_download", download)
    assert manager.check_for_updates(tmp_path)["status"] == "awaiting_approval"
    assert calls == ["/latest", "/assets/1", "/assets/2"]


def test_verify_rebuilds_and_cleans(tmp_path, feed):
    feed()
    old = Path(manager.check_for_updates(tmp_path)["staged_path"])
    unrelated = old.parent.parent / "stage-unrelated"
    unrelated.mkdir()
    (old / "ShiftPlannerApp.exe").write_bytes(b"changed")
    (old / "injected.dll").touch()
    result = manager.verify_staged(tmp_path)
    new = Path(result["staged_path"])
    assert new != old and not old.exists() and unrelated.exists()
    assert (new / "ShiftPlannerApp.exe").read_bytes() == b"test"
    assert not (new / "injected.dll").exists()
    (new.parent / manager.PACKAGE).write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        manager.verify_staged(tmp_path)
    failed = manager.check_for_updates(tmp_path)
    assert failed["error_code"] == "REVERIFY_FAILED" and "staged_path" not in failed


def test_no_space(tmp_path, feed, monkeypatch):
    feed()
    monkeypatch.setattr(manager.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert manager.check_for_updates(tmp_path)["error_code"] == "NO_SPACE"


def test_interrupted_download(tmp_path, feed):
    feed()
    root = tmp_path / "updates" / "v2"
    partial = root / "fetch-abcdefgh"
    partial.mkdir(parents=True)
    (partial / manager.PACKAGE).write_bytes(b"partial")
    (root / "state.json").write_text('{"status":"downloading"}', encoding="utf-8")
    assert manager.check_for_updates(tmp_path)["status"] == "awaiting_approval"
    assert not partial.exists()


def test_no_downgrade(tmp_path, feed):
    (feed(version="0.9.1") / manager.PACKAGE).unlink()
    assert manager.check_for_updates(tmp_path)["status"] == "up_to_date"
