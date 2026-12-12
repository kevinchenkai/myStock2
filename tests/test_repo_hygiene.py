"""公开仓库卫生（审核 R-2、R-19）：私有数据一律被忽略；包内公开日历必须进 Git。

只用合成路径名调用 `git check-ignore --no-index`，不读任何私有文件内容。
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("git") is None or not (ROOT / ".git").exists(), reason="需要 git 检出")


def _ignored(rel: str) -> bool:
    r = subprocess.run(["git", "check-ignore", "-q", "--no-index", rel], cwd=ROOT)
    return r.returncode == 0


@pytest.mark.parametrize("rel", [
    "data/mystock2.db", "data/logs/state.json", "config.yaml", "config.prod.local.yaml", "config/local/x.yaml",
    "backups/x.tar", "exports/x.json",
    "x.db", "x.db-wal", "x.db-shm", "x.db.bak", "x.db2", "x.sqlite", "x.sqlite3",
])
def test_private_paths_are_ignored(rel):
    assert _ignored(rel), rel


@pytest.mark.parametrize("rel", ["HK.csv", "US.csv", "PROVENANCE.md"])
def test_packaged_calendars_are_tracked(rel):
    path = f"mystock2/core/data/calendars/{rel}"
    assert not _ignored(path), path
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", path], cwd=ROOT, capture_output=True)
    assert tracked.returncode == 0, f"{path} 未进 Git：干净克隆将缺日历"
