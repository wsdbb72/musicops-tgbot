#!/usr/bin/env python3
"""版本号升级脚本。

规则见 VERSIONING.md：三段式 MAJOR.MINOR.PATCH，小版本逢 100 进位
（如 1.0.99 -> 1.1.0）。当前版本存于仓库根目录 VERSION 文件。

用法：
    python3 scripts/bump_version.py            # 小版本 +1（默认 patch）
    python3 scripts/bump_version.py minor      # 次版本 +1，小版本归零
    python3 scripts/bump_version.py major      # 主版本 +1，其余归零
    python3 scripts/bump_version.py --set 1.2.3
"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / 'VERSION'
PATCH_ROLLOVER = 100  # 小版本逢 100 进位


def read_version():
    text = (VERSION_FILE.read_text(encoding='utf-8') if VERSION_FILE.exists() else '0.0.0').strip()
    m = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', text)
    if not m:
        raise SystemExit(f'VERSION 文件内容不合法：{text!r}')
    return tuple(int(g) for g in m.groups())


def write_version(parts):
    VERSION_FILE.write_text(f'{parts[0]}.{parts[1]}.{parts[2]}\n', encoding='utf-8')


def bump(parts, level):
    if level == 'major':
        return (parts[0] + 1, 0, 0)
    if level == 'minor':
        return (parts[0], parts[1] + 1, 0)
    patch = parts[2] + 1
    if patch >= PATCH_ROLLOVER:  # 逢 100 进位：1.0.99 -> 1.1.0
        return (parts[0], parts[1] + 1, 0)
    return (parts[0], parts[1], patch)


def main():
    parser = argparse.ArgumentParser(description='升级仓库版本号（小版本逢 100 进位）')
    parser.add_argument('level', nargs='?', default='patch', choices=['major', 'minor', 'patch'])
    parser.add_argument('--set', dest='set_version', help='直接设置版本号，如 1.2.3')
    args = parser.parse_args()
    current = read_version()
    if args.set_version:
        m = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', args.set_version.strip())
        if not m:
            raise SystemExit('--set 需要形如 1.2.3 的三段版本号')
        new = tuple(int(g) for g in m.groups())
    else:
        new = bump(current, args.level)
    write_version(new)
    print(f'{current[0]}.{current[1]}.{current[2]} -> {new[0]}.{new[1]}.{new[2]}')


if __name__ == '__main__':
    main()
