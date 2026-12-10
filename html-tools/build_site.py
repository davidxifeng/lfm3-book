#!/usr/bin/env python3
"""
LFM3 技术报告中文版 HTML 静态站点总控构建脚本。

架构：零 TeX4HT、零补丁式正则修复，基于原生编译管线：
  main_zh.tex + zh/**/*.tex
    ├─ build/latex/main_zh.aux  → 权威章节/图表/公式编号与交叉引用
    ├─ build/latex/main_zh.bbl  → 权威 BibTeX 参考文献与作者-年份引用
    ├─ XeLaTeX + pdfcrop + pdftocairo → 高清无字体依赖 SVG（SHA-256 增量缓存）
    ├─ Bun + KaTeX              → 构建期静态数学公式预渲染（100% 离线可用）
    └─ 原子发布：build/html/site-staging/ → validate.py 门禁 → output/html/

用法：
  python3 html-tools/build_site.py
"""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aux_bbl import BibEntry, parse_aux, parse_bbl
from math_renderer import copy_katex_assets, render_math_batch
from tex_parser import (
    LatexCompiler,
    PageResult,
    TocItem,
    find_env_end,
    read_balanced,
    resolve_inputs,
    strip_comments,
)
from tikz_svg import render_all_svgs
from validate import validate_site

ROOT = Path(__file__).resolve().parent.parent
AUX_PATH = ROOT / "build" / "latex" / "main_zh.aux"
BBL_PATH = ROOT / "build" / "latex" / "main_zh.bbl"
BUILD_HTML = ROOT / "build" / "html"
STAGING_DIR = BUILD_HTML / "site-staging"
BACKUP_DIR = BUILD_HTML / "site-backup"
OUTPUT_HTML = ROOT / "output" / "html"

SITE_JS = r"""
(function(){
  const btn = document.getElementById('menu-toggle');
  const sb = document.getElementById('toc-sidebar');
  if (btn && sb) {
    btn.addEventListener('click', () => sb.classList.toggle('open'));
    document.addEventListener('click', (e) => {
      if (sb.classList.contains('open') && !sb.contains(e.target) && e.target !== btn) {
        sb.classList.remove('open');
      }
    });
  }
  const lb = document.getElementById('lightbox');
  if (lb) {
    document.querySelectorAll('img.zoomable').forEach((img) => {
      img.addEventListener('click', () => {
        lb.innerHTML = '';
        const clone = document.createElement('img');
        clone.src = img.src;
        clone.alt = img.alt || '';
        lb.appendChild(clone);
        lb.classList.add('open');
      });
    });
    lb.addEventListener('click', () => lb.classList.remove('open'));
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') lb.classList.remove('open');
    });
  }
})();
"""

REF_FILTER_JS = r"""
(function(){
  const input = document.getElementById('bib-filter');
  const items = Array.from(document.querySelectorAll('#bib-list li'));
  const count = document.getElementById('bib-count');
  if (!input) return;
  input.addEventListener('input', () => {
    const q = input.value.trim().toLowerCase();
    let shown = 0;
    for (const li of items) {
      const ok = !q || li.textContent.toLowerCase().includes(q);
      li.style.display = ok ? '' : 'none';
      if (ok) shown++;
    }
    if (count) count.textContent = `显示 ${shown} / ${items.length} 条文献`;
  });
})();
"""

SEARCH_JS = r"""
(function(){
  const input = document.getElementById('search-input');
  const out = document.getElementById('search-results');
  const meta = document.getElementById('search-meta');
  if (!input || !out) return;
  let index = [];
  function esc(s){ return s.replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
  function highlight(text, q){
    if (!q) return esc(text);
    const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'ig');
    return esc(text).replace(re, m => `<mark>${m}</mark>`);
  }
  function run(){
    const q = input.value.trim();
    if (!q) {
      meta.textContent = `共索引 ${index.length} 个章节与段落条目，输入关键词即可实时检索。`;
      out.innerHTML = '';
      return;
    }
    const ql = q.toLowerCase();
    const hits = [];
    for (const doc of index) {
      const tHit = doc.title.toLowerCase().includes(ql);
      const bPos = doc.text.toLowerCase().indexOf(ql);
      if (tHit || bPos !== -1) {
        let snippet = doc.text.slice(0, 180);
        if (bPos > 60) snippet = '…' + doc.text.slice(bPos - 50, bPos + 130) + '…';
        else if (doc.text.length > 180) snippet += '…';
        hits.push({ doc, score: tHit ? 2 : 1, snippet });
      }
    }
    hits.sort((a, b) => b.score - a.score);
    meta.textContent = `找到 ${hits.length} 条匹配结果${hits.length > 80 ? '（仅显示前 80 条）' : ''}`;
    out.innerHTML = hits.slice(0, 80).map(h =>
      `<a class="search-hit" href="${esc(h.doc.url)}">` +
      `<div class="search-hit-title">${highlight(h.doc.title, q)}</div>` +
      `<div class="search-hit-snippet">${highlight(h.snippet, q)}</div></a>`
    ).join('');
  }
  fetch('search-index.json').then(r => r.json()).then(data => {
    index = data;
    const params = new URLSearchParams(location.search);
    if (params.get('q')) input.value = params.get('q');
    run();
  });
  input.addEventListener('input', run);
})();
"""


def parse_main_structure(main_tex_path: Path) -> dict:
    """从 main_zh.tex 提取摘要、模型家族图、各主章节文件、作者名单与附录文件。"""
    raw = strip_comments(main_tex_path.read_text(encoding="utf-8"))
    body = raw.split(r"\begin{document}", 1)[1].split(r"\end{document}", 1)[0]

    # 1. 摘要正文（去掉尾部发布日期小表，改为语义化元数据条）
    m_abs = re.search(r"\\begin\{abstractbox\}(.*?)\\end\{abstractbox\}", body, flags=re.S)
    abs_raw = m_abs.group(1) if m_abs else ""
    abs_prose = re.split(r"\\vspace\{0\.7\\baselineskip\}", abs_raw)[0].strip()

    # 2. 主章节列表（\input{zh/sections/...}，区分 fig_family 与 appendix）
    section_inputs: list[str] = []
    appendix_input = "zh/sections/appendix"
    in_appendix = False
    for line in body.splitlines():
        s = line.strip()
        if s == r"\appendix":
            in_appendix = True
            continue
        m = re.match(r"\\input\{(zh/sections/[A-Za-z0-9_-]+)\}", s)
        if m:
            path = m.group(1)
            if in_appendix:
                appendix_input = path
            elif path != "zh/sections/fig_family":
                section_inputs.append(path)

    # 3. 作者名单节
    m_auth = re.search(r"(\\section\{作者名单\}.*?)\\clearpage", body, flags=re.S)
    authors_tex = m_auth.group(1).strip() if m_auth else ""

    return {
        "abstract_tex": abs_prose,
        "fig_family_path": "zh/sections/fig_family",
        "section_inputs": section_inputs,
        "authors_tex": authors_tex,
        "appendix_path": appendix_input,
    }


def extract_first_section_title(tex: str, labels: dict) -> tuple[str, str]:
    """从章节 TeX 提取首个 \\section 标题与来自 .aux 的权威编号。"""
    m = re.search(r"\\section\*?\{", tex)
    if not m:
        return "", ""
    title, nxt = read_balanced(tex, m.end() - 1)
    # 查找紧随其后的 \label
    m_lbl = re.match(r"\s*\\label\{([^{}]+)\}", tex[nxt:])
    num = ""
    if m_lbl:
        key = m_lbl.group(1).strip()
        if key in labels:
            num = labels[key].num
    clean_title = re.sub(r"\\[A-Za-z]+\{([^{}]*)\}", r"\1", title).strip()
    return num, clean_title


def render_sidebar_html(pages: list[PageResult], current_file: str) -> str:
    items_html: list[str] = []
    app_started = False
    for p in pages:
        if p.filename == "index.html":
            continue
        if p.is_appendix and not app_started:
            app_started = True
            items_html.append('<li class="toc-divider">附录与参考</li>')
        is_cur = p.filename == current_file
        cls = ' class="toc-current"' if is_cur else ""
        num_html = f'<span class="toc-num">{html.escape(p.num)}</span>' if p.num else ""
        sub_html = ""
        if is_cur and p.subsections:
            sub_lis = "".join(
                f'<li><a href="#{html.escape(s.html_id)}">'
                f'<span class="toc-num">{html.escape(s.num)}</span>{html.escape(s.title)}</a></li>'
                for s in p.subsections
            )
            sub_html = f'<ul class="toc-sub">{sub_lis}</ul>'
        items_html.append(
            f'<li{cls}><a href="{html.escape(p.filename)}">{num_html}{html.escape(p.title)}</a>{sub_html}</li>'
        )

    return f"""<aside id="toc-sidebar" aria-label="目录导航">
  <div class="toc-header">
    <a class="toc-brand" href="index.html">
      <img src="assets/images/logo_liquid.png" alt="Liquid AI">
      <span>LFM3 技术报告</span>
    </a>
    <div class="toc-tools">
      <a class="toc-pill" href="index.html">首页</a>
      <a class="toc-pill" href="search.html">全文搜索</a>
      <a class="toc-pill" href="references.html">参考文献</a>
    </div>
  </div>
  <nav class="toc-scroll">
    <ul class="toc-list">
      {''.join(items_html)}
    </ul>
  </nav>
</aside>"""


def render_prev_next_html(pages: list[PageResult], idx: int) -> str:
    prev_p = pages[idx - 1] if idx > 0 else None
    next_p = pages[idx + 1] if idx + 1 < len(pages) else None
    parts: list[str] = []
    if prev_p:
        lbl = f"{prev_p.num} {prev_p.title}".strip()
        parts.append(
            f'<a class="nav-prev" href="{html.escape(prev_p.filename)}">'
            f'<span class="nav-dir">← 上一节</span><span>{html.escape(lbl)}</span></a>'
        )
    if next_p:
        lbl = f"{next_p.num} {next_p.title}".strip()
        parts.append(
            f'<a class="nav-next" href="{html.escape(next_p.filename)}">'
            f'<span class="nav-dir">下一节 →</span><span>{html.escape(lbl)}</span></a>'
        )
    if not parts:
        return ""
    return f'<nav class="prev-next" aria-label="章节翻页">{"".join(parts)}</nav>'


def wrap_page_html(
    title: str,
    sidebar_html: str,
    main_html: str,
    prev_next_html: str = "",
    extra_js: str = "",
) -> str:
    full_title = f"{title} · LFM3 技术报告中文版" if title != "LFM3 技术报告" else "LFM3 技术报告中文版"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(full_title)}</title>
  <link rel="stylesheet" href="assets/katex/katex.min.css">
  <link rel="stylesheet" href="assets/style.css">
</head>
<body>
  <header class="mobile-bar">
    <a class="brand-mini" href="index.html">
      <img src="assets/images/logo_liquid.png" alt="Liquid AI">
      <span>LFM3 技术报告</span>
    </a>
    <button id="menu-toggle" class="menu-btn" type="button">目录</button>
  </header>
  {sidebar_html}
  <div class="page-shell">
    <main class="article-main">
      {main_html}
      {prev_next_html}
    </main>
  </div>
  <div id="lightbox" role="dialog" aria-label="放大查看图片"></div>
  <script>{SITE_JS}{extra_js}</script>
</body>
</html>
"""


def strip_html_for_search(s: str) -> str:
    s = re.sub(r"<span class=\"katex-mathml\">.*?</span>", "", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def collect_search_chunks(page: PageResult, rendered_html: str) -> list[dict]:
    chunks: list[dict] = []
    # 主标题摘要
    plain_all = strip_html_for_search(rendered_html)
    prefix = f"{page.num} " if page.num else ""
    chunks.append({"title": f"{prefix}{page.title}", "url": page.filename, "text": plain_all[:420]})
    # 按二级标题 / 图表说明提取检索片段
    for m in re.finditer(r'<(h2|h3) id="([^"]+)"[^>]*>(.*?)</\1>', rendered_html, flags=re.S):
        hid = m.group(2)
        htitle = strip_html_for_search(m.group(3)).rstrip("#").strip()
        tail = strip_html_for_search(rendered_html[m.end() : m.end() + 900])[:280]
        chunks.append({"title": f"{page.title} › {htitle}", "url": f"{page.filename}#{hid}", "text": tail})
    for m in re.finditer(r'<figure id="([^"]+)"[^>]*>.*?<figcaption>(.*?)</figcaption>', rendered_html, flags=re.S):
        fid = m.group(1)
        cap = strip_html_for_search(m.group(2))
        chunks.append({"title": f"{page.title} › {cap[:42]}", "url": f"{page.filename}#{fid}", "text": cap})
    return chunks


def build_references_html(ordered_bib: list[BibEntry]) -> str:
    lis = []
    for entry in ordered_bib:
        eid = f"cite-{html.escape(entry.key, quote=True)}"
        lis.append(f'<li id="{eid}">{entry.body_html}</li>')
    return (
        '<h1 id="sec-references" class="section-title">参考文献</h1>'
        f'<input id="bib-filter" class="filter-box" type="search" placeholder="筛选 {len(ordered_bib)} 篇参考文献（按作者、标题、年份或会议名）…">'
        f'<div id="bib-count" class="search-meta">共 {len(ordered_bib)} 条文献</div>'
        f'<ol id="bib-list" class="bib-list">{"".join(lis)}</ol>'
    )


def build_site() -> int:
    t0 = time.time()
    if not AUX_PATH.exists() or not BBL_PATH.exists():
        print("错误：缺少 build/latex/main_zh.aux 或 main_zh.bbl，请先运行 `make pdf-zh`。", file=sys.stderr)
        return 1

    labels = parse_aux(AUX_PATH)
    bib_map, bib_ordered = parse_bbl(BBL_PATH)
    print(f"[meta] 已载入 {len(labels)} 个权威标签（.aux）与 {len(bib_ordered)} 篇文献（.bbl）")

    struct = parse_main_structure(ROOT / "main_zh.tex")
    compiler = LatexCompiler(labels=labels, bib=bib_map)

    # 准备各页原始 TeX 源（展开非 TikZ \input）
    fig_family_tex = resolve_inputs(strip_comments((ROOT / f"{struct['fig_family_path']}.tex").read_text(encoding="utf-8")))
    section_sources: list[tuple[str, str, str]] = []  # (slug, filename, resolved_tex)
    for rel in struct["section_inputs"]:
        slug = Path(rel).name
        tex = resolve_inputs(strip_comments((ROOT / f"{rel}.tex").read_text(encoding="utf-8")))
        section_sources.append((slug, f"{slug}.html", tex))

    appendix_tex = resolve_inputs(strip_comments((ROOT / f"{struct['appendix_path']}.tex").read_text(encoding="utf-8")))
    authors_tex = struct["authors_tex"]

    # 第一遍：绑定所有 \label 到目标 HTML 页面，确保跨页引用零差错
    compiler.register_page_labels(fig_family_tex, "index.html")
    for _, fname, tex in section_sources:
        compiler.register_page_labels(tex, fname)
    compiler.register_page_labels(authors_tex, "authors.html")
    compiler.register_page_labels(appendix_tex, "appendix.html")

    # 第二遍：编译所有页面正文
    pages: list[PageResult] = []

    # 首页：封面 + 摘要 + fig_family + 章节卡片目录（卡片目录在所有章节编译完后填充）
    compiler.current_page = "index.html"
    compiler.current_subsections = []
    abs_html = compiler.compile_block(struct["abstract_tex"])
    fig_family_html = compiler.compile_block(fig_family_tex)
    index_page = PageResult(slug="index", filename="index.html", num="", title="LFM3 技术报告")
    pages.append(index_page)

    # 15 个主章节
    for slug, fname, tex in section_sources:
        compiler.current_page = fname
        compiler.current_subsections = []
        compiler.footnote_counter = 0
        num, title = extract_first_section_title(tex, labels)
        body_html = compiler.compile_block(tex)
        pages.append(
            PageResult(
                slug=slug,
                filename=fname,
                num=num,
                title=title,
                html_body=body_html,
                subsections=list(compiler.current_subsections),
            )
        )

    # 作者名单（第 16 节）
    compiler.current_page = "authors.html"
    compiler.current_subsections = []
    auth_num, auth_title = extract_first_section_title(authors_tex, labels)
    auth_html = compiler.compile_block(authors_tex)
    pages.append(PageResult(slug="authors", filename="authors.html", num=auth_num, title=auth_title or "作者名单", html_body=auth_html))

    # 参考文献页
    ref_html = build_references_html(bib_ordered)
    pages.append(PageResult(slug="references", filename="references.html", num="", title="参考文献", is_appendix=True, html_body=ref_html))

    # 附录页（A–J 连续阅读，所有附录子节列入侧边栏）
    compiler.current_page = "appendix.html"
    compiler.current_subsections = []
    compiler.footnote_counter = 0
    # 收集附录的各 \section{...} 作为附录页的侧边栏子目录
    app_body_html = compiler.compile_block(appendix_tex)
    app_toc: list[TocItem] = []
    for m in re.finditer(r'<h1 id="([^"]+)" class="section-title">(?:<span class="sec-num">([^<]*)</span> )?(.*?)<a class="heading-link"', app_body_html):
        app_toc.append(
            TocItem(
                level=2,
                num=m.group(2) or "",
                title=strip_html_for_search(m.group(3)),
                page_file="appendix.html",
                html_id=m.group(1),
            )
        )
    pages.append(
        PageResult(
            slug="appendix",
            filename="appendix.html",
            num="附录",
            title="补充实验与细节（A–J）",
            is_appendix=True,
            html_body=app_body_html,
            subsections=app_toc,
        )
    )

    # 构造首页主内容（含章节导航卡片）
    cards_html: list[str] = []
    for p in pages[1:]:
        tag = f"第 {p.num} 节" if p.num.isdigit() else (p.num or "参考")
        cards_html.append(
            f'<a class="chapter-card" href="{html.escape(p.filename)}">'
            f'<div class="chapter-card-num">{html.escape(tag)}</div>'
            f'<div class="chapter-card-title">{html.escape(p.title)}</div></a>'
        )
    index_page.html_body = f"""
<header class="report-hero">
  <div class="hero-kicker">
    <img src="assets/images/logo_liquid.png" alt="Liquid AI">
    <span>Liquid Foundation Models · 第三代原生多模态技术报告</span>
  </div>
  <h1>LFM3 技术报告（中文版）</h1>
  <p class="hero-subtitle">Liquid AI 团队 · 完整中文译本（<a href="authors.html">查看全部 61 位贡献者</a>）</p>
  <div class="hero-links">
    <a class="hf-badge" href="https://huggingface.co/collections/LiquidAI/lfm3" target="_blank" rel="noopener">
      <img src="assets/images/logo_hf.png" alt="Hugging Face">
      <span>Hugging Face 模型合集</span>
    </a>
    <a class="hf-badge" href="introduction.html">开始阅读正文 →</a>
    <a class="hf-badge" href="search.html">全文检索</a>
  </div>
</header>
<section class="abstract-box">
  <div class="abstract-title">摘要 / ABSTRACT</div>
  {abs_html}
  <div class="abstract-meta">
    <span><strong>发布日期：</strong>2026 年 11 月 30 日</span>
    <span><strong>联系邮箱：</strong><a href="mailto:mathias@liquid.ai"><code>mathias@liquid.ai</code></a></span>
  </div>
</section>
{fig_family_html}
<h2 class="subsection-title" id="sec-toc">报告目录</h2>
<div class="chapter-grid">{''.join(cards_html)}</div>
"""

    # 批量预渲染所有 KaTeX 数学公式
    math_map = render_math_batch(compiler.math_items)
    math_pat = re.compile(r"@@MATH_(M\d+)@@")

    def sub_math(s: str) -> str:
        return math_pat.sub(lambda m: math_map[m.group(1)], s)

    for p in pages:
        p.html_body = sub_math(p.html_body)

    # 并行渲染所有 TikZ / pgfplots 矢量图（带缓存）
    svg_paths = render_all_svgs(compiler.svg_jobs, max_workers=6)

    # 准备 Staging 目录
    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    (STAGING_DIR / "assets" / "svg").mkdir(parents=True, exist_ok=True)
    (STAGING_DIR / "assets" / "images").mkdir(parents=True, exist_ok=True)

    # 复制静态资产：CSS、KaTeX、SVGs、光栅图片
    shutil.copy2(Path(__file__).resolve().parent / "style.css", STAGING_DIR / "assets" / "style.css")
    copy_katex_assets(STAGING_DIR / "assets" / "katex")
    for slug, sp in svg_paths.items():
        shutil.copy2(sp, STAGING_DIR / "assets" / "svg" / f"{slug}.svg")

    required_images = set(compiler.raster_images) | {"images/logo_liquid.png", "images/logo_hf.png"}
    icon_max_px = {"logo_liquid.png": 240, "logo_hf.png": 72}
    sips_bin = shutil.which("sips")
    for rel in sorted(required_images):
        src_img = ROOT / rel
        if not src_img.exists():
            raise FileNotFoundError(f"缺少图片资源: {rel}")
        dst_img = STAGING_DIR / "assets" / "images" / src_img.name
        if sips_bin and src_img.name in icon_max_px:
            subprocess.run(
                [sips_bin, "-Z", str(icon_max_px[src_img.name]), str(src_img), "--out", str(dst_img)],
                check=True,
                capture_output=True,
            )
        else:
            shutil.copy2(src_img, dst_img)

    # 写入所有 HTML 页面并构建全文搜索索引
    search_index: list[dict] = []
    for idx, p in enumerate(pages):
        sidebar = render_sidebar_html(pages, p.filename)
        prev_next = render_prev_next_html(pages, idx)
        extra_js = REF_FILTER_JS if p.filename == "references.html" else ""
        full_html = wrap_page_html(p.title, sidebar, p.html_body, prev_next, extra_js)
        (STAGING_DIR / p.filename).write_text(full_html, encoding="utf-8")
        if p.filename != "references.html":
            search_index.extend(collect_search_chunks(p, p.html_body))

    # 搜索页 + 搜索索引
    search_main = (
        '<h1 id="sec-search" class="section-title">全文搜索</h1>'
        '<input id="search-input" class="filter-box" type="search" placeholder="输入中文或英文关键词（如 LiquidCodec、MOPD、具身、RULER、128K）…" autofocus>'
        '<div id="search-meta" class="search-meta">正在载入索引…</div>'
        '<div id="search-results"></div>'
    )
    search_html = wrap_page_html("全文搜索", render_sidebar_html(pages, "search.html"), search_main, "", SEARCH_JS)
    (STAGING_DIR / "search.html").write_text(search_html, encoding="utf-8")
    (STAGING_DIR / "search-index.json").write_text(json.dumps(search_index, ensure_ascii=False), encoding="utf-8")

    # 保存编译元数据供 validate.py 审计
    compile_meta = {
        "pages": len(pages) + 1,
        "svg_count": len(svg_paths),
        "raster_count": len(required_images),
        "math_count": len(compiler.math_items),
        "bib_count": len(bib_ordered),
        "search_entries": len(search_index),
        "unhandled_commands": compiler.unhandled_commands,
    }
    BUILD_HTML.mkdir(parents=True, exist_ok=True)
    meta_path = BUILD_HTML / "compile-meta.json"
    meta_path.write_text(json.dumps(compile_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # 在 Staging 上运行严格门禁验证
    ok, report = validate_site(STAGING_DIR, AUX_PATH, meta_path)
    (BUILD_HTML / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not ok:
        print(f"[FAIL] 站点质检未通过，保留 staging 于 {STAGING_DIR}，未覆盖 {OUTPUT_HTML}", file=sys.stderr)
        return 1

    # 原子替换发布到 output/html/
    OUTPUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    if BACKUP_DIR.exists():
        shutil.rmtree(BACKUP_DIR)
    if OUTPUT_HTML.exists():
        OUTPUT_HTML.rename(BACKUP_DIR)
    STAGING_DIR.rename(OUTPUT_HTML)

    elapsed = time.time() - t0
    print(
        f"[DONE] 站点已发布至 {OUTPUT_HTML.relative_to(ROOT)}/ "
        f"（{compile_meta['pages']} 页，{compile_meta['svg_count']} 张矢量 SVG，"
        f"{compile_meta['math_count']} 处静态 KaTeX 公式，{compile_meta['bib_count']} 条文献，"
        f"耗时 {elapsed:.1f}s）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(build_site())
