"""版本号规则测试：小版本逢 100 进位（1.0.99 -> 1.1.0）与 bump 脚本读写。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import bump_version as bv


def test_patch_rollover_at_100():
    assert bv.bump((1, 0, 98), 'patch') == (1, 0, 99)
    assert bv.bump((1, 0, 99), 'patch') == (1, 1, 0)   # 逢 100 进位
    assert bv.bump((2, 3, 99), 'patch') == (2, 4, 0)
    assert bv.bump((1, 0, 0), 'patch') == (1, 0, 1)


def test_minor_and_major_bump():
    assert bv.bump((1, 0, 9), 'minor') == (1, 1, 0)
    assert bv.bump((1, 2, 9), 'major') == (2, 0, 0)


def test_read_write_roundtrip(tmp_path, monkeypatch):
    f = tmp_path / 'VERSION'
    f.write_text('1.0.11\n', encoding='utf-8')
    monkeypatch.setattr(bv, 'VERSION_FILE', f)
    assert bv.read_version() == (1, 0, 11)
    bv.write_version((1, 0, 12))
    assert f.read_text(encoding='utf-8').strip() == '1.0.12'
    assert bv.read_version() == (1, 0, 12)


def test_repo_version_file_valid():
    parts = bv.read_version()
    assert parts[0] == 1 and parts[1] == 0
    assert parts[2] in range(0, 100)  # 小版本永远 < 100
