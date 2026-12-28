"""Check staged additions or a commit range before sharing (not a substitute for review)."""
import re
import subprocess
import sys
from pathlib import Path

BLOCKED = {".db", ".sqlite", ".sqlite3", ".xls", ".xlsx", ".xlsm", ".csv", ".zip",
           ".log", ".pem", ".key", ".pfx", ".png", ".jpg", ".jpeg", ".webp", ".exe"}
SENSITIVE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[\w]{30,}|github_pat_\w{30,}"
    r"|(?:192\.168|10\.\d+)\.\d+\.\d+|[A-Z]:[\\/]Users[\\/]"
    r"|[一-龥]{1,4}　[一-龥]{1,4}|(?:password|token|signing_key)['\"]?\s*[:=]\s*['\"][\w+/=-]{16,}",
    re.I,
)


def blocked(path):
    p = Path(path.lower())
    return (p.suffix in BLOCKED or p.name.startswith(".env")
            or p.name.endswith(("-wal", "-shm")) or p.name in {"settings.json", "sync-state.json"})


def check(refs):
    def diff(*args):
        return subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-renames",
                                        "--diff-filter=ACMT", *args, *refs, "--"])

    for path in diff("--name-only", "-z").decode().split("\0"):
        if path and blocked(path):
            raise SystemExit("Private data or binary path detected. Review locally.")
    for line in diff("--unified=0").decode().splitlines():
        if line.startswith("Binary files ") or (line.startswith("+") and SENSITIVE.search(line)):
            raise SystemExit("Sensitive addition or binary detected. Review locally.")


if __name__ == "__main__":
    check(sys.argv[1:] or ["--cached"])
