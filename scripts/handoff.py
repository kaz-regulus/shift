"""Publish reviewed commits only, never merge or release."""
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], encoding="utf-8").strip()


def clean():
    if git("status", "--porcelain"):
        raise SystemExit("Uncommitted files; review before sharing.")


clean()
branch = git("branch", "--show-current")
if not branch.startswith(("feature/", "fix/")):
    raise SystemExit("Task branch required")
subprocess.run(["git", "fetch", "origin"], check=True)
head = git("rev-parse", "HEAD")
base = "origin/develop"
remote = git("ls-remote", "--heads", "origin", "refs/heads/" + branch)
if remote:
    git("merge-base", "--is-ancestor", remote.split()[0], head)
commits = git("rev-list", base + ".." + head).splitlines()
if not commits:
    raise SystemExit("No task commits")
for commit in commits:
    subprocess.run([sys.executable, "scripts/check_share.py", commit + "^.." + commit], check=True)
subprocess.run([sys.executable, "scripts/verify.py", base + "..." + head], check=True)
clean()
if git("rev-parse", "HEAD") != head or git("branch", "--show-current") != branch:
    raise SystemExit("Working revision changed")
subprocess.run(["git", "push", "origin", head + ":refs/heads/" + branch], check=True)
pr = subprocess.check_output(["gh", "pr", "list", "--base", "develop", "--head", branch,
                              "--json", "url", "--jq", ".[0].url // empty"], text=True).strip()
body = f"検査済み: {head} (pytest / vitest / tsc / build)。残作業: Windows CI・検証版の確認。正式配信なし。"
command = ["comment", pr] if pr else ["create", "--draft", "--base", "develop", "--head", branch,
                                       "--title", git("log", "-1", "--format=%s")]
subprocess.run(["gh", "pr", *command, "--body", body], check=True)
