#!/usr/bin/env python3
"""
LFM3 中文 HTML 站点严格验证门禁（零宽容质量检查）。

检查项：
  1. 编译器未处理 LaTeX 命令数为 0
  2. 可见文本零原始 LaTeX 宏泄漏、零 @@MATH_ 占位符泄漏、零 ?? 未知引用
  3. 零 .katex-error 公式错误节点
  4. 每页 HTML id 无重复
  5. 全部本地链接 href 与 #fragment 锚点真实存在
  6. 全部 <img> 与 CSS 资源存在、非空，且所有 .svg 为合法 XML
  7. 与 build/latex/main_zh.aux 核对：正文所有节/图/表/公式标签均已落地为可跳转锚点

用法：
  python3 html-tools/validate.py [site_dir]
"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aux_bbl import parse_aux

ROOT = Path(__file__).resolve().parent.parent

# 绝不允许出现在可见文本中的原始 LaTeX 宏模式
RAW_TEX_PATTERNS = [
    re.compile(r"\\(?:textbf|textit|emph|texttt|underline|ref|eqref|label|cite[pt]?|input|begin|end|caption|multicolumn|makecell|cmidrule|toprule|midrule|bottomrule|base|lfmtext|lfmvl|lfmaudio|lfmomni|includegraphics|footnote|section|subsection|paragraph)\b"),
    re.compile(r"@@MATH_M\d+@@"),
]


class PageInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.hrefs: list[str] = []
        self.srcs: list[str] = []
        self.katex_errors: int = 0
        self.tables: int = 0
        self.figures: int = 0
        self.math_blocks: int = 0
        self.visible_chunks: list[str] = []
        self._skip_depth: int = 0
        self._in_code: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k: (v or "") for k, v in attrs}
        if "id" in amap and amap["id"]:
            self.ids.append(amap["id"])
        cls = amap.get("class", "")
        if "katex-error" in cls:
            self.katex_errors += 1
        if tag == "table":
            self.tables += 1
        if tag == "figure" and "report-figure" in cls:
            self.figures += 1
        if "katex" in cls.split():
            self.math_blocks += 1
        if tag == "a" and amap.get("href"):
            self.hrefs.append(amap["href"])
        if tag == "link" and amap.get("rel") == "stylesheet" and amap.get("href"):
            self.srcs.append(amap["href"])
        if tag == "img" and amap.get("src"):
            self.srcs.append(amap["src"])
        if tag in ("script", "style", "annotation"):
            self._skip_depth += 1
        if tag in ("pre", "code"):
            self._in_code += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "annotation") and self._skip_depth > 0:
            self._skip_depth -= 1
        if tag in ("pre", "code") and self._in_code > 0:
            self._in_code -= 1
    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and self._in_code == 0:
            self.visible_chunks.append(data)


def validate_site(
    site_dir: Path,
    aux_path: Path | None = None,
    meta_path: Path | None = None,
) -> tuple[bool, dict]:
    errors: list[str] = []
    warnings: list[str] = []

    html_files = sorted(site_dir.glob("*.html"))
    if not html_files:
        errors.append(f"站点目录为空（未找到 .html 文件）: {site_dir}")
        return False, {"ok": False, "errors": errors, "warnings": warnings}

    # 1. 检查未处理 LaTeX 命令
    if meta_path and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        unhandled = meta.get("unhandled_commands", [])
        if unhandled:
            errors.append(f"存在 {len(unhandled)} 处未处理的 LaTeX 命令: {unhandled[:15]}")

    page_ids: dict[str, set[str]] = {}
    all_ids: set[str] = set()
    all_links: list[tuple[str, str]] = []
    all_assets: set[str] = set()
    stats = {"pages": len(html_files), "figures": 0, "tables": 0, "katex_spans": 0, "links_checked": 0}

    for hf in html_files:
        insp = PageInspector()
        insp.feed(hf.read_text(encoding="utf-8"))
        fname = hf.name

        # 重复 ID 检查
        seen: set[str] = set()
        for eid in insp.ids:
            if eid in seen:
                errors.append(f"{fname}: 重复 HTML id=\"{eid}\"")
            seen.add(eid)
        page_ids[fname] = seen
        all_ids.update(seen)

        # KaTeX 错误节点检查
        if insp.katex_errors:
            errors.append(f"{fname}: 检测到 {insp.katex_errors} 处 KaTeX 渲染错误")

        stats["figures"] += insp.figures
        stats["tables"] += insp.tables
        stats["katex_spans"] += insp.math_blocks

        # 可见文本原始 TeX / ?? 检查
        visible = " ".join(insp.visible_chunks)
        for pat in RAW_TEX_PATTERNS:
            for m in pat.finditer(visible):
                ctx = visible[max(0, m.start() - 25) : m.end() + 25].strip()
                errors.append(f"{fname}: 可见文本泄漏原始 TeX ({m.group(0)}): ...{ctx}...")
        for m in re.finditer(r"\?\?", visible):
            ctx = visible[max(0, m.start() - 25) : m.end() + 25].strip()
            errors.append(f"{fname}: 可见文本存在未解析引用 '??': ...{ctx}...")

        for href in insp.hrefs:
            all_links.append((fname, href))
        for src in insp.srcs:
            all_assets.add(src)

    # 2. 检查全部站内链接与锚点
    for src_page, href in all_links:
        if href.startswith(("http://", "https://", "mailto:", "javascript:")):
            continue
        stats["links_checked"] += 1
        path_part, frag = urldefrag(href)
        target_page = path_part if path_part else src_page
        target_file = site_dir / target_page
        if not target_file.exists():
            errors.append(f"{src_page}: 断链目标文件不存在: {href}")
            continue
        if frag and target_page in page_ids and frag not in page_ids[target_page]:
            errors.append(f"{src_page}: 断锚点 #{frag} 在 {target_page} 中不存在")

    # 3. 检查全部静态资源（SVG、图片、CSS）
    svg_checked = 0
    for rel in sorted(all_assets):
        if rel.startswith(("http://", "https://", "data:")):
            continue
        p = site_dir / rel
        if not p.exists() or p.stat().st_size == 0:
            errors.append(f"缺失或空的静态资源: {rel}")
            continue
        if p.suffix.lower() == ".svg":
            svg_checked += 1
            try:
                ET.fromstring(p.read_text(encoding="utf-8"))
            except ET.ParseError as e:
                errors.append(f"SVG XML 语法错误 ({rel}): {e}")
    stats["svgs_checked"] = svg_checked

    # 4. 与 build/latex/main_zh.aux 核对权威标签覆盖率
    if aux_path and aux_path.exists():
        aux_labels = parse_aux(aux_path)
        missing_labels: list[str] = []
        for key, info in aux_labels.items():
            # pgfplots 图例内部标签（如 gputextlegend）不生成正文锚点
            if key.endswith("legend"):
                continue
            if info.html_id not in all_ids:
                missing_labels.append(f"{key} ({info.html_id})")
        stats["aux_labels_total"] = len(aux_labels)
        if missing_labels:
            errors.append(f"有 {len(missing_labels)} 个 .aux 标签未映射到站点锚点: {missing_labels[:12]}")

    ok = len(errors) == 0
    report = {
        "ok": ok,
        "stats": stats,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
    if ok:
        print(
            f"[PASS] HTML 站点质检通过：{stats['pages']} 页，"
            f"{stats['figures']} 图，{stats['tables']} 表，"
            f"{stats['svgs_checked']} SVG，{stats['katex_spans']} 公式，"
            f"{stats['links_checked']} 站内链接，错误 0"
        )
    else:
        print(f"[FAIL] HTML 站点质检发现 {len(errors)} 个错误：", file=sys.stderr)
        for e in errors[:25]:
            print(f"  ERROR: {e}", file=sys.stderr)
    return ok, report


def main() -> int:
    site_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "output" / "html"
    aux_path = ROOT / "build" / "latex" / "main_zh.aux"
    meta_path = ROOT / "build" / "html" / "compile-meta.json"
    ok, _ = validate_site(site_dir, aux_path, meta_path)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
