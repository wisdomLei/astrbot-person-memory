#!/usr/bin/env python3
"""把两个插件分别打包为可上传 AstrBot 的 zip（输出到 dist/，不纳入版本控制）。

用法：
    python tools/build_release_zips.py [--out dist]
"""
from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
PLUGINS = ("memory_person", "message_archive")
SKIP_DIRS = {"__pycache__", ".pytest_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def build(plugin: str, out_dir: Path) -> Path:
    src = PLUGINS_DIR / plugin
    if not (src / "metadata.yaml").is_file():
        raise SystemExit(f"缺少插件目录或 metadata.yaml：{src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{plugin}.zip"
    count = 0
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(PLUGINS_DIR)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            zf.write(path, rel.as_posix())
            count += 1
    print(f"{target}: {count} 个文件，{target.stat().st_size} 字节")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="构建插件发布 zip")
    parser.add_argument("--out", default=str(ROOT / "dist"), help="输出目录（默认 dist/）")
    args = parser.parse_args()
    out_dir = Path(args.out)
    for plugin in PLUGINS:
        build(plugin, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
