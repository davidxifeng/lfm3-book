#!/usr/bin/env python3
"""
XeLaTeX + pdfcrop + pdftocairo 矢量图渲染器（带 SHA-256 缓存与并行构建）。

直接用与主 PDF 完全一致的 XeLaTeX + Noto CJK SC + pgfplots + embodied_style.tex
将每一个 TikZ / pgfplots 图表编译为无字体依赖的高清 SVG，彻底避免 TeX4HT 转换失真。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "build" / "html" / "svg-cache"

# 缓存版本：修改导言区或渲染参数时递增，自动触发缓存刷新
RENDERER_VERSION = "v1"

STANDALONE_TEMPLATE = r"""% !TEX program = xelatex
\documentclass[10pt]{article}
\usepackage[paperwidth=9in,paperheight=12in,margin=0.4in]{geometry}
\pagestyle{empty}
\usepackage{xcolor}
\usepackage{liquid_color}
\usepackage{graphicx}
\usepackage{amsmath,amssymb,mathtools}
\usepackage{mathpazo}
\usepackage{booktabs,array,makecell}
\usepackage{pgfplots}
\pgfplotsset{compat=1.18}
\usepgfplotslibrary{groupplots}
\usetikzlibrary{arrows.meta, positioning, shapes.geometric, fit, backgrounds, calc, patterns}
\usepackage{xeCJK}
\setCJKmainfont[BoldFont={Noto Serif CJK SC Bold},ItalicFont={Noto Serif CJK SC},AutoFakeSlant=0.17]{Noto Serif CJK SC}
\setCJKsansfont[BoldFont={Noto Sans CJK SC Bold},ItalicFont={Noto Sans CJK SC},AutoFakeSlant=0.17]{Noto Sans CJK SC}
\setCJKmonofont[BoldFont={Noto Sans CJK SC Bold}]{Noto Sans Mono CJK SC}
\xeCJKsetup{CJKmath=true}
\newcommand{\base}{LFM3-1.7B-Base}
\newcommand{\lfmtext}{LFM3-1.7B}
\newcommand{\lfmvl}{LFM3-VL-2B}
\newcommand{\lfmaudio}{LFM3-Audio-2B}
\newcommand{\lfmomni}{LFM3-Omni-2B}
\input{zh/figures/embodied_style}
\begin{document}
\begin{minipage}{6.5in}
\centering
__BODY__
\end{minipage}
\end{document}
"""


@dataclass
class VectorFigureJob:
    slug: str
    tex_body: str
    needs_two_pass: bool = False


def _collect_dependency_hash(tex_body: str) -> str:
    """计算图源码 + 所引用的 \\input 文件 + embodied_style.tex 的综合 SHA-256。"""
    h = hashlib.sha256()
    h.update(RENDERER_VERSION.encode())
    h.update(STANDALONE_TEMPLATE.encode())
    h.update(tex_body.encode("utf-8"))

    style_path = ROOT / "zh" / "figures" / "embodied_style.tex"
    if style_path.exists():
        h.update(style_path.read_bytes())

    for m in re.finditer(r"\\input\{([^{}]+)\}", tex_body):
        rel = m.group(1).strip()
        p = ROOT / (rel if rel.endswith(".tex") else f"{rel}.tex")
        if p.exists():
            h.update(rel.encode())
            h.update(p.read_bytes())

    for m in re.finditer(r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}", tex_body):
        rel = m.group(1).strip()
        p = ROOT / rel
        if p.exists():
            h.update(rel.encode())
            h.update(str(p.stat().st_mtime_ns).encode())

    return h.hexdigest()[:16]


def render_one_svg(job: VectorFigureJob) -> tuple[str, Path, bool]:
    """渲染单个矢量图到缓存 SVG，返回 (slug, svg_path, cache_hit)。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = _collect_dependency_hash(job.tex_body)
    cached_svg = CACHE_DIR / f"{job.slug}-{digest}.svg"
    if cached_svg.exists() and cached_svg.stat().st_size > 200:
        return job.slug, cached_svg, True

    work_dir = CACHE_DIR / f"_work_{job.slug}_{digest}"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    tex_path = work_dir / f"{job.slug}.tex"
    pdf_path = work_dir / f"{job.slug}.pdf"
    cropped_pdf = work_dir / f"{job.slug}-crop.pdf"
    out_svg = work_dir / f"{job.slug}.svg"

    tex_src = STANDALONE_TEMPLATE.replace("__BODY__", job.tex_body)
    tex_path.write_text(tex_src, encoding="utf-8")

    env = os.environ.copy()
    env["TEXINPUTS"] = f"{ROOT}:{work_dir}:" + env.get("TEXINPUTS", "")

    passes = 2 if (job.needs_two_pass or r"\ref*" in job.tex_body or "legend to name" in job.tex_body) else 1
    for _ in range(passes):
        proc = subprocess.run(
            ["xelatex", "-interaction=nonstopmode", f"-output-directory={work_dir}", str(tex_path)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0 or not pdf_path.exists():
            tail = (proc.stdout + "\n" + proc.stderr)[-1200:]
            raise RuntimeError(f"XeLaTeX 渲染矢量图 {job.slug} 失败 (rc={proc.returncode}):\n{tail}")

    crop = subprocess.run(
        ["pdfcrop", "--margins", "4 4 4 4", str(pdf_path), str(cropped_pdf)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if crop.returncode != 0 or not cropped_pdf.exists():
        raise RuntimeError(f"pdfcrop 裁剪 {job.slug} 失败:\n{crop.stderr}")

    cairo = subprocess.run(
        ["pdftocairo", "-svg", str(cropped_pdf), str(out_svg)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if cairo.returncode != 0 or not out_svg.exists():
        raise RuntimeError(f"pdftocairo 转 SVG {job.slug} 失败:\n{cairo.stderr}")

    # 确保 SVG 根元素具备 viewBox，便于浏览器响应式等比缩放
    svg_text = out_svg.read_text(encoding="utf-8", errors="replace")
    if "viewBox=" not in svg_text[:400]:
        mw = re.search(r'width="([0-9.]+)(?:pt|px)?"', svg_text[:400])
        mh = re.search(r'height="([0-9.]+)(?:pt|px)?"', svg_text[:400])
        if mw and mh:
            vb = f'viewBox="0 0 {mw.group(1)} {mh.group(1)}" '
            svg_text = svg_text.replace("<svg ", f"<svg {vb}", 1)
    cached_svg.write_text(svg_text, encoding="utf-8")
    shutil.rmtree(work_dir, ignore_errors=True)
    return job.slug, cached_svg, False


def render_all_svgs(jobs: list[VectorFigureJob], max_workers: int = 6) -> dict[str, Path]:
    """并行渲染全部矢量图，返回 slug -> svg_path 映射。"""
    results: dict[str, Path] = {}
    if not jobs:
        return results
    hits = 0
    misses = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(render_one_svg, job): job.slug for job in jobs}
        for fut in as_completed(futs):
            slug, path, hit = fut.result()
            results[slug] = path
            if hit:
                hits += 1
            else:
                misses += 1
    print(f"[svg] 共 {len(results)} 张矢量图（缓存命中 {hits}，新渲染 {misses}）")
    return results
