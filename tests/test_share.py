import runpy
from pathlib import Path

import pytest

guard = runpy.run_path(str(Path(__file__).parents[1] / "scripts/check_share.py"))


@pytest.mark.parametrize("path", ["data/db.sqlite-wal", ".env.local", "work.XLSX", "screen.png",
                                  "profile/settings.json", "nested/a.db", "secret.pem"])
def test_private_file(path):
    assert guard["blocked"](path)


def test_content():
    assert not guard["blocked"]("scripts/verify.py")
    assert guard["SENSITIVE"].search("ghp_" + "x" * 36)
    assert not guard["SENSITIVE"].search("http://127.0.0.1:8765")
