"""Standalone supervisor. Never import the application or initialize its database."""
import ctypes
import hashlib
import http.client
import json
import ntpath
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import webbrowser
import zipfile
from contextlib import contextmanager

EXE = "ShiftPlannerApp.exe"
WAIT = 90
MESSAGES = {
    "BUSY": "本体の起動・更新・復旧中です。しばらく待って再度起動してください。",
    "PORT": "起動ポートが使用中です。他のアプリの終了またはポート設定を確認してください。",
    "MISSING": "本体が不足しています。配布フォルダ一式を確認してください。",
    "START": "本体の起動を確認できません。設定とデータ保存先を確認してください。",
    "UPDATE": "更新を確定できませんでした。旧版で起動後、更新を再確認してください。",
    "HOLD": "復旧を停止しました。勤務データと新旧アプリを削除せず、管理者へ連絡してください。",
    "IO": "保存先・設定・空き容量と書込権限を確認してください。",
}


class Failure(Exception):
    pass


def notify(code):
    text = f"{code}: {MESSAGES.get(code, MESSAGES['IO'])}"
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, text, "ShiftPlanner", 0x30)
    else:
        print(text, file=sys.stderr)


def read(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


def write(path, **value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(value).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


@contextmanager
def exclusive(path):
    # Share mode zero remains effective until both supervisor and child close it.
    if os.name == "nt":
        from ctypes import wintypes as w
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
        create.restype = w.HANDLE
        handle = create(str(path), 0xC0000000, 0, None, 4, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()
            if error in (32, 33):
                raise Failure("BUSY")
            raise ctypes.WinError(error)
        try:
            yield handle
        finally:
            ctypes.windll.kernel32.CloseHandle(w.HANDLE(handle))
    else:
        import fcntl
        with path.open("a+b") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure("BUSY") from None
            yield stream.fileno()


def spawn(app, data, probe, handles):
    env = dict(os.environ, SHIFT_UPDATE_PROBE=probe, SHIFT_PLANNER_DATA_DIR=str(data),
               SHIFT_PLANNER_NO_BROWSER="1", PYINSTALLER_RESET_ENVIRONMENT="1")
    if os.name != "nt":
        return subprocess.Popen([str(app / EXE)], cwd=app, env=env, pass_fds=tuple(handles))
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {"handle_list": list(handles)}
    try:
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        return subprocess.Popen([str(app / EXE)], cwd=app, env=env, startupinfo=startup,
                                close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        for handle in handles:
            os.set_handle_inheritable(handle, False)


def ready(port, probe, version=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        if response.status != 200 or response.getheader("X-Shift-Ready") != probe:
            return False
        body = json.loads(response.read(8192))
        return isinstance(body, dict) and body.get("status") == "ok" and (
            version is None or body.get("version") == version
        )
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def check_port(port):
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            raise Failure("PORT") from None


def digest(stream):
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(db):
    values = []
    for suffix in ("", "-wal", "-journal"):
        try:
            with Path(str(db) + suffix).open("rb") as f:
                values.append(digest(f))
        except FileNotFoundError:
            values.append(None)
    if not values[0]:
        raise Failure("HOLD")
    return values


def verify_db(db):
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise Failure("HOLD")
        conn.execute("SELECT id FROM schedule_periods LIMIT 1").fetchall()
    finally:
        conn.close()


def check_app(app):
    if (not (app / EXE).is_file() or not (app / "_internal").is_dir()
            or app.resolve() != app):
        raise Failure("MISSING")


def check_build(current, new, version):
    installed = current / "_internal"
    metadata = Path(getattr(sys, "_MEIPASS", installed))
    bundle = new / "_internal"
    info = read(installed / "build-info.json")
    channel = read(metadata / "build-info.json")["channel"]
    if (channel not in {"preview", "stable"} or info["channel"] != channel
            or read(bundle / "build-info.json") != {"version": version, "channel": channel}
            or tuple(map(int, version.split("."))) <= tuple(map(int, info["version"].split(".")))
            or (bundle / "release-public.pem").read_bytes() != (metadata / "release-public.pem").read_bytes()):
        raise Failure("UPDATE")


def verify_signature(package, version, expected):
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.exceptions import InvalidSignature
    import base64

    root = Path(sys._MEIPASS)
    manifest = read(package.with_name("shift-v2.json"))
    signature = base64.b64decode(manifest.pop("signature"), validate=True)
    key = load_pem_public_key((root / "release-public.pem").read_bytes())
    try:
        key.verify(signature, json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    except InvalidSignature as exc:
        raise Failure("UPDATE") from exc
    if (manifest["format"] != 2 or manifest["min_launcher"] != 1
            or manifest["channel"] != read(root / "build-info.json")["channel"]
            or manifest["version"] != version or manifest["package_sha256"] != expected):
        raise Failure("UPDATE")


def unpack(package, expected, dest):
    with package.open("rb") as f:
        if digest(f) != expected:
            raise Failure("UPDATE")
        with zipfile.ZipFile(f) as z:
            prefix = "app/" if "app/" + EXE in z.namelist() else ""
            if sum(i.file_size for i in z.infolist()) + 32 * 1024**2 > shutil.disk_usage(dest).free:
                raise Failure("UPDATE")
            for item in z.infolist():
                name = item.filename
                if prefix and name == prefix:
                    continue
                parts = name.removeprefix(prefix).removesuffix("/").split("/")
                if (not name.startswith(prefix) or stat.S_ISLNK(item.external_attr >> 16)
                        or any(not p or p.endswith((" ", ".")) or "\\" in p or ":" in p
                               or ntpath.isreserved(p) for p in parts)
                        or not (parts == [EXE] or parts[0] == "_internal")):
                    raise Failure("UPDATE")
                target = dest.joinpath(*parts)
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(item) as source, target.open("xb") as out:
                        shutil.copyfileobj(source, out)
        if digest(f) != expected:
            raise Failure("UPDATE")
    check_app(dest)


class Supervisor:
    def __init__(self, root, data):
        self.root, self.data = root, data
        self.app = root / "app"
        self.db = data / "instance" / "shift_planner.db"
        self.updates = data / "updates"
        self.request = self.updates / "apply-request.json"
        self.result = self.updates / "apply-result.json"
        self.journal = root / ".shift-update.json"
        self.state = data / "launcher-state.json"
        settings = data / "settings.json"
        self.port = int(read(settings).get("port", 8765)) if settings.exists() else 8765
        if not 1 <= self.port <= 65535:
            raise Failure("IO")

    def record(self, status, version, code):
        write(self.result, status=status, version=version, code=code)

    def switch(self, probe):
        request = read(self.request)
        version = request["version"]
        package = Path(request["package_path"])
        if (request.get("probe") != probe or not re.fullmatch(r"\d+\.\d+\.\d+", version)
                or not package.is_absolute() or self.updates not in package.resolve().parents):
            raise Failure("UPDATE")
        check_app(self.app)
        verify_db(self.db)
        verify_signature(package, version, request["package_sha256"])
        work = Path(tempfile.mkdtemp(prefix=".shift-update-", dir=self.root))
        new = work / "new"
        new.mkdir()
        try:
            unpack(package, request["package_sha256"], new)
            check_build(self.app, new, version)
        except Exception:
            shutil.rmtree(work, ignore_errors=True)
            raise
        self.record("applying", version, "SWITCH")
        write(self.journal, work=work.name, version=version, data=str(self.data),
              before=fingerprint(self.db), phase="switch")
        self.app.rename(work / "old")
        new.rename(self.app)
        return version

    def recover(self):
        if not self.journal.exists():
            return
        state = read(self.journal)
        work = self.root / state["work"]
        if (state["data"] != str(self.data) or work.parent != self.root
                or not work.name.startswith(".shift-update-") or work.resolve() != work):
            raise Failure("HOLD")
        version = state["version"]
        if state["phase"] == "confirmed":
            check_app(self.app)
            self.record("success", version, "OK")
        else:
            if state["phase"] != "switch" or fingerprint(self.db) != state["before"]:
                self.record("blocked", version, "HOLD")
                raise Failure("HOLD")
            old = work / "old"
            if old.exists():
                check_app(old)
                if self.app.exists():
                    self.app.rename(work / "failed")
                old.rename(self.app)
            elif not (work / "new").exists() and not (work / "failed").exists():
                raise Failure("HOLD")
            check_app(self.app)
            self.record("failed", version, "ROLLBACK")
        self.journal.unlink()
        if work.is_dir() and not work.is_junction():
            shutil.rmtree(work, ignore_errors=True)

    def launch(self, handles, version):
        check_app(self.app)
        check_port(self.port)
        probe = secrets.token_hex(32)
        write(self.state, status="updating" if version else "starting", probe=probe, port=self.port)
        child = spawn(self.app, self.data, probe, handles)
        deadline = time.monotonic() + WAIT
        while child.poll() is None and time.monotonic() < deadline:
            if ready(self.port, probe, version):
                if version:
                    verify_db(self.db)
                    if child.poll() is not None:
                        raise Failure("START")
                    state = read(self.journal)
                    write(self.journal, **dict(state, phase="confirmed"))
                    self.recover()
                write(self.state, status="ready", probe=probe, port=self.port)
                if os.getenv("SHIFT_PLANNER_NO_BROWSER") != "1":
                    webbrowser.open(f"http://127.0.0.1:{self.port}")
                return child.wait(), probe
            time.sleep(0.25)
        if child.poll() is None:
            # Never switch files under a live process or kill a possible DB writer.
            raise Failure("HOLD")
        raise Failure("START")

    def run(self, handles):
        self.updates.mkdir(exist_ok=True)
        write(self.state, status="recovering")
        self.recover()
        self.request.unlink(missing_ok=True)
        version = None
        while True:
            try:
                exit_code, probe = self.launch(handles, version)
            except Failure as e:
                if not version or str(e) != "START":
                    raise
                self.recover()
                notify("UPDATE")
                version = None
                continue
            write(self.state, status="stopped")
            if exit_code or not self.request.is_file():
                return exit_code
            write(self.state, status="updating")
            try:
                version = self.switch(probe)
            except (OSError, ValueError, KeyError, TypeError, Failure, sqlite3.Error,
                    zipfile.BadZipFile, RuntimeError):
                if self.journal.exists():
                    self.recover()
                else:
                    self.record("failed", "", "UPDATE")
                notify("UPDATE")
                version = None
            finally:
                self.request.unlink(missing_ok=True)


def main():
    try:
        root = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
        configured = os.getenv("SHIFT_PLANNER_DATA_DIR")
        if getattr(sys, "frozen", False) and read(Path(sys._MEIPASS) / "build-info.json")["channel"] == "preview":
            configured = configured or str(Path(os.environ["LOCALAPPDATA"]) / "ShiftPlannerPreview")
            os.environ.pop("SHIFT_PLANNER_NAS_ROOT", None)
            os.environ.pop("SHIFT_PLANNER_INITIAL_SETTINGS_XLSX", None)
        data = (Path(configured) if configured else
                Path(os.environ["LOCALAPPDATA"]) / "ShiftPlanner" / "ShiftPlanner").expanduser().resolve()
        if os.name == "nt" and (str(data).startswith("\\\\") or
                ctypes.windll.kernel32.GetDriveTypeW(data.anchor) != 3):
            raise Failure("IO")
        data.mkdir(parents=True, exist_ok=True)
        supervisor = Supervisor(root, data)
        try:
            with exclusive(data / "launcher.lock") as a, exclusive(root / ".shift.lock") as b:
                return supervisor.run([a, b])
        except Failure as e:
            if str(e) == "BUSY" and supervisor.state.exists():
                info = read(supervisor.state)
                if (info.get("status") == "ready" and info.get("port") == supervisor.port
                        and ready(supervisor.port, info["probe"])):
                    if os.getenv("SHIFT_PLANNER_NO_BROWSER") != "1":
                        webbrowser.open(f"http://127.0.0.1:{supervisor.port}")
                    return 0
            raise
    except Failure as e:
        notify(str(e))
    except Exception:
        notify("IO")
    return 1


if __name__ == "__main__":
    sys.exit(main())
