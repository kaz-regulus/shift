#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if ! python3 -c 'import sys; assert sys.version_info[:2] == (3,14)'; then
  command -v uv >/dev/null || { echo 'Python 3.14 or uv required'; exit 1; }
  uv venv --python 3.14 --seed --allow-existing .venv
else
  python3 -m venv .venv
fi
node -e 'if (Number(process.versions.node.split(".")[0]) !== 22) throw Error("Node 22 required")'
.venv/bin/python -m pip install -e '.[dev]'
npm ci
