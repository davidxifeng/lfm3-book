#!/usr/bin/env python3
"""
LFM3 技术报告中文翻译脚手架与进度管理工具。

用法：
  python3 scripts/scaffold.py init     # 创建 zh/ 目录结构（不覆盖已有译文）
  python3 scripts/scaffold.py manifest # 输出待翻译文件清单（JSON）
  python3 scripts/scaffold.py status   # 查看所有文件的翻译进度
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ZH_ROOT = ROOT / "zh"

# 纯坐标/图例数据文件（不含需要翻译的英文散文），由 zh/floats 直接复用原文件
SHARED_RAW_TABLES = {
    "tables/gpu_text_plot.tex",
    "tables/gpu_vl_plot.tex",
    "tables/lat_text_0.tex",
    "tables/lat_text_1.tex",
    "tables/lat_vl_0.tex",
    "tables/lat_vl_1.tex",
}

SOURCE_DIRS = ["sections", "floats", "tables", "figures"]


def collect_manifest() -> dict:
    translate_files: list[dict] = []
    shared_files: list[str] = []

    for d in SOURCE_DIRS:
        src_dir = ROOT / d
        if not src_dir.is_dir():
            continue
        for src in sorted(src_dir.glob("*.tex")):
            rel = src.relative_to(ROOT).as_posix()
            if rel in SHARED_RAW_TABLES:
                shared_files.append(rel)
                continue
            dst = ZH_ROOT / rel
            translate_files.append(
                {
                    "src": rel,
                    "dst": dst.relative_to(ROOT).as_posix(),
                    "category": d,
                    "bytes": src.stat().st_size,
                    "lines": len(src.read_text(encoding="utf-8").splitlines()),
                    "exists": dst.exists(),
                }
            )

    return {
        "translate": translate_files,
        "shared_raw": sorted(shared_files),
    }


def cmd_init() -> None:
    for d in SOURCE_DIRS:
        (ZH_ROOT / d).mkdir(parents=True, exist_ok=True)
    print(f"已创建目录结构：{', '.join(f'zh/{d}/' for d in SOURCE_DIRS)}")


def cmd_status() -> None:
    manifest = collect_manifest()
    items = manifest["translate"]
    by_cat: dict[str, list[dict]] = {}
    for item in items:
        by_cat.setdefault(item["category"], []).append(item)

    total = len(items)
    done = sum(1 for x in items if x["exists"])
    print(f"翻译文件总进度：{done}/{total} ({100.0 * done / max(total, 1):.1f}%)")
    print(f"共享原始数据文件（免翻译）：{len(manifest['shared_raw'])} 个")
    print()
    for cat in SOURCE_DIRS:
        cat_items = by_cat.get(cat, [])
        cat_done = sum(1 for x in cat_items if x["exists"])
        print(f"[{cat}] {cat_done}/{len(cat_items)}")
        missing = [x["src"] for x in cat_items if not x["exists"]]
        if missing:
            for m in missing:
                print(f"  - 待译: {m}")
        else:
            print("  ✓ 全部已生成")


def cmd_manifest() -> None:
    print(json.dumps(collect_manifest(), ensure_ascii=False, indent=2))


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "init":
        cmd_init()
    elif cmd == "status":
        cmd_status()
    elif cmd == "manifest":
        cmd_manifest()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
