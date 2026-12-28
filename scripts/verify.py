"""Run the same checks on Windows and in Cloud."""
import os
import subprocess
import sys

npm = "npm.cmd" if os.name == "nt" else "npm"
npx = "npx.cmd" if os.name == "nt" else "npx"
for command in (
    [sys.executable, "scripts/check_share.py", *sys.argv[1:]],
    [npm, "test", "--", "--run"],
    [npx, "tsc", "--noEmit"],
    [npm, "run", "build"],
    [sys.executable, "-m", "pytest"],
):
    subprocess.run(command, check=True)
