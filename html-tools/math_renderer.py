#!/usr/bin/env python3
"""
构建期 KaTeX 批量数学公式预渲染器（经 Bun 单次调用渲染全书公式）。

将全部行内/行间 LaTeX 公式在构建期静态编译为 KaTeX HTML + MathML，
同时将 katex.min.css 与 woff2 字体打包至站点本地 assets/katex/，
实现 100% 离线可用、零客户端 JS 延迟与零公式渲染报错。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KATEX_DIR = ROOT / "build" / "html" / "katex-tool"
KATEX_DIST = KATEX_DIR / "node_modules" / "katex" / "dist"

KATEX_JS = r"""
const katex = require("katex");
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const macros = {
  "\\norm": "\\left\\lVert #1 \\right\\rVert",
  "\\act": "\\xrightarrow{#1}",
  "\\eps": "\\varepsilon",
  "\\calA": "\\mathcal{A}",
  "\\calR": "\\mathcal{R}",
  "\\calX": "\\mathcal{X}",
  "\\calP": "\\mathcal{P}",
  "\\calQ": "\\mathcal{Q}",
  "\\calI": "\\mathcal{I}",
  "\\calG": "\\mathcal{G}",
  "\\calS": "\\mathcal{S}",
  "\\calT": "\\mathcal{T}",
  "\\calH": "\\mathcal{H}",
  "\\calU": "\\mathcal{U}",
  "\\calO": "\\mathcal{O}",
  "\\calD": "\\mathcal{D}",
  "\\RE": "\\mathbb{R}",
  "\\ods": "\\mathbf{1}_{\\{#1\\}}",
  "\\base": "\\text{LFM3-1.7B-Base}",
  "\\lfmtext": "\\text{LFM3-1.7B}",
  "\\lfmvl": "\\text{LFM3-VL-2B}",
  "\\lfmaudio": "\\text{LFM3-Audio-2B}",
  "\\lfmomni": "\\text{LFM3-Omni-2B}",
};
const out = [];
const errors = [];
for (const item of input) {
  try {
    const html = katex.renderToString(item.tex, {
      displayMode: !!item.display,
      macros,
      throwOnError: true,
      strict: "ignore",
      trust: false,
    });
    out.push({ id: item.id, html });
  } catch (err) {
    errors.push({ id: item.id, tex: item.tex, error: String(err) });
    out.push({ id: item.id, html: `<span class="katex-error">${item.tex}</span>` });
  }
}
process.stdout.write(JSON.stringify({ out, errors }));
"""


def ensure_katex() -> None:
    if (KATEX_DIST / "katex.min.css").exists():
        return
    KATEX_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(["bun", "init", "-y"], cwd=str(KATEX_DIR), check=True, capture_output=True)
    subprocess.run(["bun", "add", "katex"], cwd=str(KATEX_DIR), check=True, capture_output=True)


def render_math_batch(items: list[dict]) -> dict[str, str]:
    """批量渲染 [{"id": "...", "tex": "...", "display": bool}] -> {id: html}。"""
    ensure_katex()
    if not items:
        return {}
    proc = subprocess.run(
        ["bun", "-e", KATEX_JS],
        cwd=str(KATEX_DIR),
        input=json.dumps(items, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    payload = json.loads(proc.stdout)
    errors = payload.get("errors", [])
    if errors:
        detail = "\n".join(f"  - {e['id']}: {e['tex']!r} -> {e['error']}" for e in errors[:10])
        raise RuntimeError(f"KaTeX 渲染发现 {len(errors)} 处数学公式错误:\n{detail}")
    print(f"[math] KaTeX 构建期预渲染 {len(items)} 处公式（0 错误）")
    return {x["id"]: x["html"] for x in payload["out"]}


def copy_katex_assets(dest_dir: Path) -> None:
    """将 katex.min.css 与 woff2 字体复制到站点本地 assets/katex/。"""
    ensure_katex()
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(KATEX_DIST / "katex.min.css", dest_dir / "katex.min.css")
    fonts_dst = dest_dir / "fonts"
    fonts_dst.mkdir(parents=True, exist_ok=True)
    for woff2 in (KATEX_DIST / "fonts").glob("*.woff2"):
        shutil.copy2(woff2, fonts_dst / woff2.name)
