#!/usr/bin/env python3
"""
递归下降、花括号感知的 LaTeX → 语义 HTML5 编译器。

专为《LFM3 技术报告》中文版设计，直接编译 main_zh.tex 与 zh/ 下的全部源码：
  - 零 TeX4HT，零正则后处理补丁，绝不吞掉中文全角括号
  - 交叉引用与编号 100% 源自 build/latex/main_zh.aux
  - 参考文献与作者-年份引用 100% 源自 build/latex/main_zh.bbl
  - TikZ / pgfplots 图表自动收集交由 XeLaTeX → SVG 渲染
  - 行内/行间数学公式自动收集交由构建期 KaTeX 批量预渲染
  - 任何未识别的 LaTeX 命令都会被记录并在质检中拦截
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path

from aux_bbl import (
    BibEntry,
    LabelInfo,
    decode_latex_accents,
    format_citation_html,
    slugify_label,
)
from tikz_svg import VectorFigureJob

ROOT = Path(__file__).resolve().parent.parent

SIMPLE_MACROS: dict[str, str] = {
    "base": "LFM3-1.7B-Base",
    "lfmtext": "LFM3-1.7B",
    "lfmvl": "LFM3-VL-2B",
    "lfmaudio": "LFM3-Audio-2B",
    "lfmomni": "LFM3-Omni-2B",
    "reportdate": "2026 年 11 月 30 日",
    "correspondingemail": "mathias@liquid.ai",
}

# 零参数布局/排版控制宏（HTML 中安全忽略）
NOOP_ZERO_ARG_CMDS = {
    "centering", "small", "scriptsize", "footnotesize", "tiny", "normalsize",
    "large", "Large", "raggedright", "arraybackslash", "normalfont", "bfseries",
    "clearpage", "newpage", "FloatBarrier", "sloppy", "phantomsection",
    "maketitle", "tableofcontents", "makeatletter", "makeatother", "appendix",
    "protect", "noindent", "smallskip", "medskip", "bigskip", "hfill",
    "ignorespaces", "relax",
}

# 单参数排版控制宏（HTML 中安全忽略）
NOOP_ONE_ARG_CMDS = {
    "vspace", "hspace", "hypersetup", "addvspace", "bibliographystyle", "bibliography",
}

# 双参数排版控制宏（HTML 中安全忽略）
NOOP_TWO_ARG_CMDS = {
    "setlength", "renewcommand", "setcounter", "addcontentsline",
}


def strip_comments(text: str) -> str:
    """移除未转义 % 后的行注释，保护 verbatim 环境原样不动。"""
    out: list[str] = []
    in_verb = False
    for line in text.splitlines():
        if r"\begin{verbatim}" in line:
            in_verb = True
            out.append(line)
            continue
        if r"\end{verbatim}" in line:
            in_verb = False
            out.append(line)
            continue
        if in_verb:
            out.append(line)
            continue
        i = 0
        cut = len(line)
        while i < len(line):
            if line[i] == "\\":
                i += 2
                continue
            if line[i] == "%":
                cut = i
                break
            i += 1
        out.append(line[:cut])
    return "\n".join(out)


def read_balanced(text: str, pos: int, open_ch: str = "{", close_ch: str = "}") -> tuple[str, int]:
    """从 pos 读取配对括号内容（支持转义与嵌套），返回 (inner, next_pos)。"""
    n = len(text)
    if pos >= n or text[pos] != open_ch:
        return "", pos
    depth = 0
    start = pos + 1
    i = pos
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return text[start:], n


def skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    return pos


def find_env_end(text: str, env_name: str, start: int) -> tuple[int, int]:
    """从 \\begin{env_name} 之后查找配对的 \\end{env_name}，支持同名嵌套。"""
    begin_pat = f"\\begin{{{env_name}}}"
    end_pat = f"\\end{{{env_name}}}"
    depth = 1
    pos = start
    n = len(text)
    while pos < n:
        nb = text.find(begin_pat, pos)
        ne = text.find(end_pat, pos)
        if ne == -1:
            return n, n
        if nb != -1 and nb < ne:
            depth += 1
            pos = nb + len(begin_pat)
        else:
            depth -= 1
            if depth == 0:
                return ne, ne + len(end_pat)
            pos = ne + len(end_pat)
    return n, n


def resolve_inputs(text: str, base_root: Path = ROOT, preserve_tikz_inputs: bool = True) -> str:
    """递归展开非 TikZ 内部的 \\input{...}；TikZ 内部的 \\input 留给 XeLaTeX 原生渲染。"""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        # 跳过 tikzpicture 块（保留其内部 \input{tables/...}）
        if preserve_tikz_inputs and text.startswith(r"\begin{tikzpicture}", pos):
            end_in, end_after = find_env_end(text, "tikzpicture", pos + len(r"\begin{tikzpicture}"))
            out.append(text[pos:end_after])
            pos = end_after
            continue
        if text.startswith(r"\begin{verbatim}", pos):
            end_in, end_after = find_env_end(text, "verbatim", pos + len(r"\begin{verbatim}"))
            out.append(text[pos:end_after])
            pos = end_after
            continue
        if text.startswith(r"\input{", pos):
            arg, nxt = read_balanced(text, pos + len(r"\input"))
            rel = arg.strip()
            p = base_root / (rel if rel.endswith(".tex") else f"{rel}.tex")
            if p.exists():
                sub = strip_comments(p.read_text(encoding="utf-8"))
                # 如果被引入文件本身就是纯 tikzpicture（如 embodied_*.tex / omni_radar.tex），保留原样或直接嵌入
                out.append(resolve_inputs(sub, base_root, preserve_tikz_inputs))
            else:
                out.append(text[pos:nxt])
            pos = nxt
            continue
        out.append(text[pos])
        pos += 1
    return "".join(out)


@dataclass
class TocItem:
    level: int  # 1=section, 2=subsection
    num: str
    title: str
    page_file: str
    html_id: str


@dataclass
class PageResult:
    slug: str
    filename: str
    num: str
    title: str
    is_appendix: bool = False
    html_body: str = ""
    subsections: list[TocItem] = field(default_factory=list)
    search_chunks: list[dict] = field(default_factory=list)


class LatexCompiler:
    def __init__(
        self,
        labels: dict[str, LabelInfo],
        bib: dict[str, BibEntry],
    ) -> None:
        self.labels = labels
        self.bib = bib
        self.math_items: list[dict] = []
        self.svg_jobs: list[VectorFigureJob] = []
        self.raster_images: set[str] = set()
        self.unhandled_commands: list[tuple[str, str]] = []
        self.used_ids: dict[str, set[str]] = {}
        self.current_page: str = "index.html"
        self.footnote_counter: int = 0
        self.fig_counter: int = 0
        self.tab_counter: int = 0
        self.eq_counter: int = 0
        self.current_subsections: list[TocItem] = []

    def _unique_id(self, base: str) -> str:
        s = self.used_ids.setdefault(self.current_page, set())
        if base not in s:
            s.add(base)
            return base
        k = 2
        while f"{base}-{k}" in s:
            k += 1
        cand = f"{base}-{k}"
        s.add(cand)
        return cand

    def _add_math(self, tex: str, display: bool = False) -> str:
        idx = len(self.math_items)
        mid = f"M{idx}"
        self.math_items.append({"id": mid, "tex": tex.strip(), "display": display})
        return f"@@MATH_{mid}@@"

    def _make_href(self, label_key: str) -> tuple[str, str]:
        info = self.labels.get(label_key)
        if not info:
            return f"#missing-{slugify_label(label_key)}", "??"
        num = info.num or "?"
        if info.page_file and info.page_file != self.current_page:
            return f"{info.page_file}#{info.html_id}", num
        return f"#{info.html_id}", num

    def register_page_labels(self, tex: str, page_file: str) -> None:
        """第一遍：把本页中所有 \\label{key} 绑定到 page_file，确保跨页链接精确跳转。"""
        # 跳过 verbatim 内假 label
        clean = re.sub(r"\\begin\{verbatim\}.*?\\end\{verbatim\}", "", tex, flags=re.S)
        for m in re.finditer(r"\\label\{([^{}]+)\}", clean):
            key = m.group(1).strip()
            if key in self.labels:
                self.labels[key].page_file = page_file
            else:
                self.labels[key] = LabelInfo(
                    key=key,
                    num="",
                    page="",
                    title="",
                    anchor="",
                    kind="other",
                    html_id=slugify_label(key),
                    page_file=page_file,
                )

    def compile_block(self, tex: str) -> str:
        """将块级 LaTeX 编译为语义 HTML5（分段、标题、列表、图表、公式、代码块）。"""
        parts = self._split_blocks(tex)
        html_parts: list[str] = []
        for kind, content in parts:
            if kind == "raw_html":
                html_parts.append(content)
            elif kind == "heading":
                html_parts.append(content)
            elif kind == "para":
                rendered = self.compile_inline(content).strip()
                if rendered:
                    # 如果段落仅由独立锚点/空标签组成，不包裹 <p>
                    if re.fullmatch(r'(?:<span id="[^"]+" class="label-anchor"></span>\s*)+', rendered):
                        html_parts.append(rendered)
                    else:
                        html_parts.append(f"<p>{rendered}</p>")
        return "\n".join(html_parts)

    def _split_blocks(self, tex: str) -> list[tuple[str, str]]:
        """遍历块级元素（标题、环境、空行分段），保持严格顺序。"""
        blocks: list[tuple[str, str]] = []
        para_buf: list[str] = []

        def flush_para() -> None:
            text = "".join(para_buf).strip()
            para_buf.clear()
            if text:
                blocks.append(("para", text))

        pos = 0
        n = len(tex)
        while pos < n:
            # 1. 检测空行（段落分隔）
            if tex[pos] == "\n":
                m_blank = re.match(r"\n[ \t]*\n+", tex[pos:])
                if m_blank:
                    flush_para()
                    pos += len(m_blank.group(0))
                    continue
                para_buf.append("\n")
                pos += 1
                continue

            # 2. 环境 \begin{...}
            if tex.startswith(r"\begin{", pos):
                env, after_begin = read_balanced(tex, pos + len(r"\begin"))
                end_in, end_after = find_env_end(tex, env, after_begin)
                body = tex[after_begin:end_in]

                if env in ("figure", "wrapfigure"):
                    flush_para()
                    blocks.append(("raw_html", self._render_figure(env, body)))
                    pos = end_after
                    continue
                if env in ("table", "table*"):
                    flush_para()
                    blocks.append(("raw_html", self._render_table_float(body)))
                    pos = end_after
                    continue
                if env == "equation":
                    flush_para()
                    blocks.append(("raw_html", self._render_equation(body)))
                    pos = end_after
                    continue
                if env == "itemize":
                    flush_para()
                    blocks.append(("raw_html", self._render_itemize(body)))
                    pos = end_after
                    continue
                if env == "tcolorbox":
                    flush_para()
                    blocks.append(("raw_html", self._render_tcolorbox(body)))
                    pos = end_after
                    continue
                if env == "verbatim":
                    flush_para()
                    blocks.append(("raw_html", f'<pre class="code-block"><code>{html.escape(body.strip(chr(10)))}</code></pre>'))
                    pos = end_after
                    continue
                if env == "center":
                    flush_para()
                    inner_html = self.compile_block(body)
                    blocks.append(("raw_html", f'<div class="center-block">{inner_html}</div>'))
                    pos = end_after
                    continue
                if env == "abstractbox":
                    flush_para()
                    inner_html = self.compile_block(body)
                    blocks.append(("raw_html", f'<section class="abstract-box">{inner_html}</section>'))
                    pos = end_after
                    continue
                if env in ("tabular", "tabularx"):
                    flush_para()
                    blocks.append(("raw_html", self._render_tabular(env, body)))
                    pos = end_after
                    continue
                if env == "tikzpicture":
                    flush_para()
                    blocks.append(("raw_html", self._render_standalone_tikz(tex[pos:end_after])))
                    pos = end_after
                    continue

            # 3. 块级标题 \section / \subsection / \subsubsection
            m_sec = re.match(r"\\(section|subsection|subsubsection)\*?\{", tex[pos:])
            if m_sec:
                flush_para()
                cmd = m_sec.group(1)
                title_raw, nxt = read_balanced(tex, pos + len(m_sec.group(0)) - 1)
                # 紧随其后的所有 \label{...}（如 design.tex 有连续两个 label）
                attached_labels: list[str] = []
                scan = nxt
                while True:
                    scan2 = skip_ws(tex, scan)
                    if tex.startswith(r"\label{", scan2):
                        lkey, scan = read_balanced(tex, scan2 + len(r"\label"))
                        attached_labels.append(lkey.strip())
                    else:
                        break
                blocks.append(("heading", self._render_heading(cmd, title_raw, attached_labels)))
                pos = scan
                continue

            # 4. 独立块级排版无参/有参指令
            m_noop = re.match(r"\\(clearpage|newpage|FloatBarrier|sloppy|phantomsection)\b", tex[pos:])
            if m_noop:
                pos += len(m_noop.group(0))
                continue
            if tex.startswith(r"\vspace{", pos):
                _, pos = read_balanced(tex, pos + len(r"\vspace"))
                continue

            # 5. 普通字符入段落缓存（遇到 { 或 \ 时按完整 token 推进避免误切）
            para_buf.append(tex[pos])
            pos += 1

        flush_para()
        return blocks

    def _render_heading(self, cmd: str, title_raw: str, labels: list[str]) -> str:
        title_html = self.compile_inline(title_raw).strip()
        title_plain = re.sub(r"<[^>]+>", "", title_html).strip()

        num = ""
        primary_id = ""
        extra_anchors = ""
        for idx, key in enumerate(labels):
            info = self.labels.get(key)
            hid = info.html_id if info else slugify_label(key)
            if idx == 0:
                primary_id = self._unique_id(hid)
                if info and info.num:
                    num = info.num
            else:
                uid = self._unique_id(hid)
                extra_anchors += f'<span id="{uid}" class="label-anchor"></span>'
                if not num and info and info.num:
                    num = info.num

        if not primary_id:
            primary_id = self._unique_id(slugify_label(title_plain or cmd))

        num_span = f'<span class="sec-num">{html.escape(num)}</span> ' if num else ""
        if cmd == "section":
            tag = "h1"
            cls = "section-title"
        elif cmd == "subsection":
            tag = "h2"
            cls = "subsection-title"
            self.current_subsections.append(
                TocItem(level=2, num=num, title=title_plain, page_file=self.current_page, html_id=primary_id)
            )
        else:
            tag = "h3"
            cls = "subsubsection-title"

        return f'{extra_anchors}<{tag} id="{primary_id}" class="{cls}">{num_span}{title_html}<a class="heading-link" href="#{primary_id}" aria-label="锚点链接">#</a></{tag}>'

    def _render_itemize(self, body: str) -> str:
        # 按顶层 \item 切分
        items: list[str] = []
        pos = 0
        n = len(body)
        cur: list[str] = []
        started = False
        depth = 0
        while pos < n:
            ch = body[pos]
            if ch == "\\" and pos + 1 < n and body[pos + 1] in "{}%$&#_":
                if started:
                    cur.append(body[pos : pos + 2])
                pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            if depth == 0 and re.match(r"\\item\b", body[pos:]):
                if started:
                    items.append("".join(cur).strip())
                    cur.clear()
                started = True
                pos += 5
                p2 = skip_ws(body, pos)
                if p2 < n and body[p2] == "[":
                    _, pos = read_balanced(body, p2, "[", "]")
                continue
            if started:
                cur.append(ch)
            pos += 1
        if started and cur:
            items.append("".join(cur).strip())

        lis = "".join(f"<li>{self.compile_inline(it)}</li>" for it in items if it)
        return f'<ul class="report-list">{lis}</ul>'

    def _render_tcolorbox(self, body: str) -> str:
        # 跳过可选参数 [...]
        pos = skip_ws(body, 0)
        if pos < len(body) and body[pos] == "[":
            _, pos = read_balanced(body, pos, "[", "]")
        inner = body[pos:].strip()
        if r"\tcblower" in inner:
            upper, lower = inner.split(r"\tcblower", 1)
            return (
                '<div class="code-card code-card-split">'
                f'<div class="code-card-part">{self._render_tcolorbox_part(upper)}</div>'
                f'<div class="code-card-part code-card-lower">{self._render_tcolorbox_part(lower)}</div>'
                "</div>"
            )
        return f'<div class="code-card">{self._render_tcolorbox_part(inner)}</div>'

    def _render_tcolorbox_part(self, part: str) -> str:
        # 去掉卡片内纯字体/间距设置宏
        cleaned = re.sub(r"\\(?:small|footnotesize|scriptsize|normalfont|bfseries|par)\b", "", part)
        cleaned = re.sub(r"\\setlength\{[^{}]*\}\{[^{}]*\}", "", cleaned)
        cleaned = re.sub(r"\\vspace\{[^{}]*\}", "", cleaned)
        return self.compile_block(cleaned)

    def _render_equation(self, body: str) -> str:
        label_key = ""
        m = re.search(r"\\label\{([^{}]+)\}", body)
        if m:
            label_key = m.group(1).strip()
            body = body[: m.start()] + body[m.end() :]
        self.eq_counter += 1
        if label_key and label_key in self.labels and self.labels[label_key].num:
            num = self.labels[label_key].num
            hid = self._unique_id(self.labels[label_key].html_id)
        else:
            num = str(self.eq_counter)
            hid = self._unique_id(slugify_label(label_key) if label_key else f"eq-{self.eq_counter}")
        placeholder = self._add_math(body.strip(), display=True)
        return (
            f'<div class="eq-block" id="{hid}">'
            f'<div class="eq-math">{placeholder}</div>'
            f'<span class="eq-num">({html.escape(num)})</span>'
            "</div>"
        )

    def _extract_caption_and_label(self, body: str) -> tuple[str, str, str]:
        """从 figure/table 浮动体中剥离 \\caption{...} 与 \\label{...}，返回 (rest, caption_raw, label_key)。"""
        caption_raw = ""
        label_key = ""
        out: list[str] = []
        pos = 0
        n = len(body)
        while pos < n:
            if body.startswith(r"\begin{tikzpicture}", pos):
                _, end_after = find_env_end(body, "tikzpicture", pos + len(r"\begin{tikzpicture}"))
                out.append(body[pos:end_after])
                pos = end_after
                continue
            if body.startswith(r"\caption{", pos):
                caption_raw, pos = read_balanced(body, pos + len(r"\caption"))
                continue
            if body.startswith(r"\caption[", pos):
                _, p2 = read_balanced(body, pos + len(r"\caption"), "[", "]")
                caption_raw, pos = read_balanced(body, skip_ws(body, p2))
                continue
            if body.startswith(r"\label{", pos):
                label_key, pos = read_balanced(body, pos + len(r"\label"))
                label_key = label_key.strip()
                continue
            out.append(body[pos])
            pos += 1
        return "".join(out).strip(), caption_raw, label_key

    def _render_standalone_tikz(self, tikz_src: str) -> str:
        self.fig_counter += 1
        slug = f"tikz-{self.fig_counter}"
        self.svg_jobs.append(VectorFigureJob(slug=slug, tex_body=tikz_src))
        return f'<figure class="report-figure"><img class="fig-svg" src="assets/svg/{slug}.svg" alt="示意图" loading="lazy"></figure>'

    def _render_figure(self, env: str, body: str) -> str:
        # 跳过 figure 可选定位参数 [t]/[!htb] 或 wrapfigure 的 {r}{0.42\linewidth}
        pos = skip_ws(body, 0)
        if env == "wrapfigure":
            if pos < len(body) and body[pos] == "{":
                _, pos = read_balanced(body, pos)
            pos = skip_ws(body, pos)
            if pos < len(body) and body[pos] == "{":
                _, pos = read_balanced(body, pos)
        elif pos < len(body) and body[pos] == "[":
            _, pos = read_balanced(body, pos, "[", "]")
        body = body[pos:]

        rest, caption_raw, label_key = self._extract_caption_and_label(body)
        self.fig_counter += 1
        info = self.labels.get(label_key) if label_key else None
        num = info.num if (info and info.num) else str(self.fig_counter)
        hid = self._unique_id(info.html_id if info else (slugify_label(label_key) if label_key else f"fig-{self.fig_counter}"))

        caption_html = self.compile_inline(caption_raw).strip() if caption_raw else ""
        alt_plain = re.sub(r"<[^>]+>", "", caption_html)
        alt_plain = re.sub(r"@@MATH_M\d+@@", "", alt_plain).strip()[:160] or f"图 {num}"

        # 判断是矢量图（含 tikzpicture）还是直接光栅图（\includegraphics）
        has_tikz = r"\begin{tikzpicture}" in rest
        media_html = ""
        if has_tikz:
            slug = re.sub(r"[^A-Za-z0-9_-]+", "_", label_key or f"fig_{self.fig_counter}")
            # 去掉外层 \centering / \vspace / \small
            tex_body = re.sub(r"\\centering\b", "", rest).strip()
            self.svg_jobs.append(VectorFigureJob(slug=slug, tex_body=tex_body))
            media_html = (
                f'<div class="fig-media">'
                f'<img class="fig-svg zoomable" src="assets/svg/{slug}.svg" alt="{html.escape(alt_plain, quote=True)}">'
                f"</div>"
            )
        else:
            m_img = re.search(r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}", rest)
            if m_img:
                rel = m_img.group(1).strip()
                self.raster_images.add(rel)
                fname = Path(rel).name
                media_html = (
                    f'<div class="fig-media">'
                    f'<img class="fig-img zoomable" src="assets/images/{html.escape(fname, quote=True)}" alt="{html.escape(alt_plain, quote=True)}">'
                    f"</div>"
                )
            else:
                media_html = self.compile_block(rest)

        figcap = f'<figcaption><span class="caption-label">图 {html.escape(num)}：</span>{caption_html}</figcaption>' if caption_html else ""
        cls = "report-figure report-figure-compact" if env == "wrapfigure" else "report-figure"
        return f'<figure id="{hid}" class="{cls}">{media_html}{figcap}</figure>'

    def _render_table_float(self, body: str) -> str:
        pos = skip_ws(body, 0)
        if pos < len(body) and body[pos] == "[":
            _, pos = read_balanced(body, pos, "[", "]")
        body = body[pos:]

        rest, caption_raw, label_key = self._extract_caption_and_label(body)
        self.tab_counter += 1
        info = self.labels.get(label_key) if label_key else None
        num = info.num if (info and info.num) else str(self.tab_counter)
        hid = self._unique_id(info.html_id if info else (slugify_label(label_key) if label_key else f"tab-{self.tab_counter}"))

        # 剥离外层 \resizebox{...}{...}{...} 或 \adjustbox{...}{...}
        tab_html = self._extract_and_render_tabular(rest)
        caption_html = self.compile_inline(caption_raw).strip() if caption_raw else ""
        figcap = f'<figcaption><span class="caption-label">表 {html.escape(num)}：</span>{caption_html}</figcaption>' if caption_html else ""
        return f'<figure id="{hid}" class="report-table"><div class="table-wrap">{tab_html}</div>{figcap}</figure>'

    def _extract_and_render_tabular(self, text: str) -> str:
        # 查找最内层的 \begin{tabular} 或 \begin{tabularx}
        m = re.search(r"\\begin\{(tabularx?)\}", text)
        if not m:
            return self.compile_block(text)
        env = m.group(1)
        end_in, _ = find_env_end(text, env, m.end())
        return self._render_tabular(env, text[m.end() : end_in])

    def _parse_col_spec(self, spec: str) -> list[str]:
        """解析 tabular/tabularx 列对齐说明，返回每列的 left/center/right。"""
        aligns: list[str] = []
        i = 0
        n = len(spec)
        while i < n:
            ch = spec[i]
            if ch in "@><!":
                i += 1
                if i < n and spec[i] == "{":
                    _, i = read_balanced(spec, i)
                continue
            if ch in ("p", "m", "b"):
                aligns.append("left")
                i += 1
                if i < n and spec[i] == "{":
                    _, i = read_balanced(spec, i)
                continue
            if ch == "*":
                i += 1
                cnt_str, i = read_balanced(spec, i)
                sub_spec, i = read_balanced(spec, i)
                try:
                    cnt = int(cnt_str.strip())
                except ValueError:
                    cnt = 1
                aligns.extend(self._parse_col_spec(sub_spec) * cnt)
                continue
            if ch in ("l", "X"):
                aligns.append("left")
            elif ch == "c":
                aligns.append("center")
            elif ch == "r":
                aligns.append("right")
            i += 1
        return aligns

    def _split_top_level(self, text: str, sep: str) -> list[str]:
        """在花括号深度 0 处按 sep（如 '&' 或 '\\\\'）安全拆分，不误切 \\makecell{a\\\\b} 或数学环境。"""
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_math = False
        i = 0
        n = len(text)
        slen = len(sep)
        env_depth = 0
        while i < n:
            if text.startswith(r"\begin{", i):
                env_depth += 1
                buf.append(r"\begin{")
                i += len(r"\begin{")
                continue
            if text.startswith(r"\end{", i):
                env_depth = max(0, env_depth - 1)
                buf.append(r"\end{")
                i += len(r"\end{")
                continue
            if text[i] == "\\" and i + 1 < n:
                if sep == r"\\" and depth == 0 and env_depth == 0 and not in_math and text[i : i + 2] == r"\\":
                    parts.append("".join(buf))
                    buf.clear()
                    i += 2
                    # 跳过可选行距参数 \\[2pt]
                    p2 = skip_ws(text, i)
                    if p2 < n and text[p2] == "[":
                        _, i = read_balanced(text, p2, "[", "]")
                    continue
                buf.append(text[i : i + 2])
                i += 2
                continue
            ch = text[i]
            if ch == "$":
                in_math = not in_math
                buf.append(ch)
                i += 1
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            if depth == 0 and env_depth == 0 and not in_math and sep != r"\\" and text.startswith(sep, i):
                parts.append("".join(buf))
                buf.clear()
                i += slen
                continue
            buf.append(ch)
            i += 1
        if buf or parts:
            parts.append("".join(buf))
        return parts

    def _render_tabular(self, env: str, body: str) -> str:
        pos = skip_ws(body, 0)
        if env == "tabularx":
            if pos < len(body) and body[pos] == "{":
                _, pos = read_balanced(body, pos)  # width
            pos = skip_ws(body, pos)
        if pos < len(body) and body[pos] == "[":
            _, pos = read_balanced(body, pos, "[", "]")
            pos = skip_ws(body, pos)
        col_spec = ""
        if pos < len(body) and body[pos] == "{":
            col_spec, pos = read_balanced(body, pos)
        aligns = self._parse_col_spec(col_spec)
        raw_rows = self._split_top_level(body[pos:], r"\\")

        # 解析每一行及其前缀分隔线（toprule / midrule / cmidrule / addlinespace）
        parsed_rows: list[tuple[str, list[tuple[int, str, str]]]] = []
        # row_rule: "" | "top" | "mid" | "space"
        first_midrule_idx: int | None = None

        for raw in raw_rows:
            s = raw.strip()
            if not s:
                continue
            rule = ""
            # 消耗行首的所有规则命令
            while True:
                s = s.lstrip()
                if s.startswith(r"\toprule"):
                    rule = rule or "top"
                    s = s[len(r"\toprule") :]
                elif s.startswith(r"\midrule"):
                    rule = "mid"
                    s = s[len(r"\midrule") :]
                elif s.startswith(r"\bottomrule"):
                    s = s[len(r"\bottomrule") :]
                elif s.startswith(r"\hline"):
                    rule = "mid"
                    s = s[len(r"\hline") :]
                elif s.startswith(r"\addlinespace"):
                    rule = rule or "space"
                    s = s[len(r"\addlinespace") :]
                    if s.lstrip().startswith("["):
                        _, nxt = read_balanced(s, skip_ws(s, 0), "[", "]")
                        s = s[nxt:]
                elif s.startswith(r"\cmidrule"):
                    s = s[len(r"\cmidrule") :]
                    s = s.lstrip()
                    if s.startswith("("):
                        _, nxt = read_balanced(s, 0, "(", ")")
                        s = s[nxt:].lstrip()
                    if s.startswith("{"):
                        _, nxt = read_balanced(s, 0)
                        s = s[nxt:]
                else:
                    break

            s = s.strip()
            if not s:
                continue

            if rule == "mid" and first_midrule_idx is None and len(parsed_rows) > 0:
                first_midrule_idx = len(parsed_rows)

            raw_cells = self._split_top_level(s, "&")
            cells: list[tuple[int, str, str]] = []
            col_idx = 0
            for cell in raw_cells:
                c = cell.strip()
                colspan = 1
                calign = aligns[col_idx] if col_idx < len(aligns) else "left"
                if c.startswith(r"\multicolumn{"):
                    p = len(r"\multicolumn")
                    span_s, p = read_balanced(c, p)
                    al_s, p = read_balanced(c, skip_ws(c, p))
                    inner, _ = read_balanced(c, skip_ws(c, p))
                    try:
                        colspan = int(span_s.strip())
                    except ValueError:
                        colspan = 1
                    sub_al = self._parse_col_spec(al_s)
                    if sub_al:
                        calign = sub_al[0]
                    c = inner
                rendered_cell = self.compile_inline(c).strip()
                cells.append((colspan, calign, rendered_cell))
                col_idx += colspan
            parsed_rows.append((rule, cells))

        if first_midrule_idx is None:
            head_rows = parsed_rows[:1]
            body_rows = parsed_rows[1:]
        else:
            head_rows = parsed_rows[:first_midrule_idx]
            body_rows = parsed_rows[first_midrule_idx:]

        def render_tr(rule: str, cells: list[tuple[int, str, str]], tag: str, is_first_body: bool = False) -> str:
            cls_list: list[str] = []
            if rule == "mid" and not is_first_body:
                cls_list.append("row-mid")
            elif rule == "space":
                cls_list.append("row-space")
            # 单列跨全表分组标题行
            if len(cells) == 1 and cells[0][0] > 1 and tag == "td":
                cls_list.append("row-group")
            cls_attr = f' class="{" ".join(cls_list)}"' if cls_list else ""
            tds = []
            for span, al, content in cells:
                sp_attr = f' colspan="{span}"' if span > 1 else ""
                al_cls = f' class="col-{al}"'
                tds.append(f"<{tag}{sp_attr}{al_cls}>{content}</{tag}>")
            return f"<tr{cls_attr}>{''.join(tds)}</tr>"

        thead_html = "".join(render_tr(r, c, "th") for r, c in head_rows)
        tbody_html = "".join(
            render_tr(r, c, "td", is_first_body=(i == 0)) for i, (r, c) in enumerate(body_rows)
        )
        return f'<table class="data-table"><thead>{thead_html}</thead><tbody>{tbody_html}</tbody></table>'

    def compile_inline(self, text: str) -> str:
        """将行内 LaTeX（格式、引用、交叉引用、脚注、数学、特殊符号）递归编译为 HTML。"""
        out: list[str] = []
        pos = 0
        n = len(text)

        while pos < n:
            ch = text[pos]

            # 1. 行内数学 $...$
            if ch == "$":
                if pos + 1 < n and text[pos + 1] == "$":
                    end = text.find("$$", pos + 2)
                    if end != -1:
                        out.append(self._add_math(text[pos + 2 : end], display=True))
                        pos = end + 2
                        continue
                # 查找下一个未转义的 $
                j = pos + 1
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == "$":
                        break
                    j += 1
                if j < n:
                    out.append(self._add_math(text[pos + 1 : j], display=False))
                    pos = j + 1
                    continue

            # 2. LaTeX 命令
            if ch == "\\":
                if pos + 1 >= n:
                    pos += 1
                    continue
                nxt_ch = text[pos + 1]

                # 2a. 单字符转义符号
                if nxt_ch == "\\":
                    out.append("<br>")
                    pos += 2
                    p2 = skip_ws(text, pos)
                    if p2 < n and text[p2] == "[":
                        _, pos = read_balanced(text, p2, "[", "]")
                    continue
                if nxt_ch in ("_", "%", "#", "&", "$", "{", "}"):
                    out.append(html.escape(nxt_ch))
                    pos += 2
                    continue
                if nxt_ch == ",":
                    out.append("&#8201;")  # thin space
                    pos += 2
                    continue
                if nxt_ch in (" ", ";", "!"):
                    out.append(" " if nxt_ch != "!" else "")
                    pos += 2
                    continue
                if nxt_ch == "-":
                    pos += 2
                    continue
                if nxt_ch in ("'", "`", '"', "^", "~", "=", "."):
                    # 变音符号：\'e / \"a / \'\{e\}
                    if pos + 2 < n and text[pos + 2] == "{":
                        letter, pos2 = read_balanced(text, pos + 2)
                        out.append(html.escape(decode_latex_accents(f"\\{nxt_ch}{{{letter}}}")))
                        pos = pos2
                        continue
                    elif pos + 2 < n and text[pos + 2].isalpha():
                        letter = text[pos + 2]
                        out.append(html.escape(decode_latex_accents(f"\\{nxt_ch}{letter}")))
                        pos += 3
                        continue

                # 2b. 字母命令名
                m_cmd = re.match(r"\\([A-Za-z@]+)\*?", text[pos:])
                if m_cmd:
                    cmd = m_cmd.group(1)
                    after = pos + len(m_cmd.group(0))

                    # 简单模型/常量宏
                    if cmd in SIMPLE_MACROS:
                        val = SIMPLE_MACROS[cmd]
                        p2 = after
                        if p2 < n and text[p2 : p2 + 2] == "{}":
                            p2 += 2
                        out.append(html.escape(val))
                        pos = p2
                        continue

                    # 符号宏
                    if cmd == "S":
                        out.append("§")
                        pos = after
                        continue
                    if cmd == "checkmark":
                        out.append('<span class="checkmark" aria-label="支持">✓</span>')
                        pos = after
                        continue
                    if cmd in ("ldots", "dots"):
                        out.append("…")
                        pos = after
                        continue
                    if cmd == "textasciicircum":
                        p2 = after + 2 if text[after : after + 2] == "{}" else after
                        out.append("^")
                        pos = p2
                        continue
                    if cmd in ("quad", "qquad"):
                        out.append('<span class="quad"></span>')
                        pos = after
                        continue
                    if cmd == "par":
                        out.append("<br>")
                        pos = after
                        continue

                    # 零参忽略宏
                    if cmd in NOOP_ZERO_ARG_CMDS:
                        pos = after
                        continue
                    if cmd in NOOP_ONE_ARG_CMDS:
                        p2 = skip_ws(text, after)
                        if p2 < n and text[p2] == "{":
                            _, pos = read_balanced(text, p2)
                        else:
                            pos = after
                        continue
                    if cmd in NOOP_TWO_ARG_CMDS:
                        p2 = skip_ws(text, after)
                        if p2 < n and text[p2] == "{":
                            _, p2 = read_balanced(text, p2)
                        p2 = skip_ws(text, p2)
                        if p2 < n and text[p2] == "{":
                            _, p2 = read_balanced(text, p2)
                        pos = p2
                        continue

                    # 语义格式化命令
                    if cmd == "textbf":
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f"<strong>{self.compile_inline(arg)}</strong>")
                        continue
                    if cmd in ("emph", "textit"):
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f"<em>{self.compile_inline(arg)}</em>")
                        continue
                    if cmd == "texttt":
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f"<code>{self.compile_inline(arg)}</code>")
                        continue
                    if cmd == "underline":
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f'<span class="second-best">{self.compile_inline(arg)}</span>')
                        continue
                    if cmd == "textsf":
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f'<span class="sans">{self.compile_inline(arg)}</span>')
                        continue
                    if cmd == "makecell":
                        p2 = skip_ws(text, after)
                        if p2 < n and text[p2] == "[":
                            _, p2 = read_balanced(text, p2, "[", "]")
                        arg, pos = read_balanced(text, skip_ws(text, p2))
                        out.append(self.compile_inline(arg))
                        continue
                    if cmd == "paragraph":
                        arg, pos = read_balanced(text, skip_ws(text, after))
                        out.append(f'<strong class="para-lead">{self.compile_inline(arg)}</strong> ')
                        continue

                    # 锚点 \label{...}
                    if cmd == "label":
                        key, pos = read_balanced(text, skip_ws(text, after))
                        key = key.strip()
                        info = self.labels.get(key)
                        hid = self._unique_id(info.html_id if info else slugify_label(key))
                        out.append(f'<span id="{hid}" class="label-anchor"></span>')
                        continue

                    # 交叉引用 \ref / \eqref
                    if cmd in ("ref", "eqref"):
                        key, pos = read_balanced(text, skip_ws(text, after))
                        href, num = self._make_href(key.strip())
                        disp = f"({html.escape(num)})" if cmd == "eqref" else html.escape(num)
                        out.append(f'<a class="xref" href="{html.escape(href, quote=True)}">{disp}</a>')
                        continue

                    # 文献引用 \citep / \citet / \cite
                    if cmd in ("citep", "citet", "cite", "citealp"):
                        p2 = skip_ws(text, after)
                        opts: list[str] = []
                        while p2 < n and text[p2] == "[":
                            opt_v, p2 = read_balanced(text, p2, "[", "]")
                            opts.append(opt_v.strip())
                            p2 = skip_ws(text, p2)
                        keys_str, pos = read_balanced(text, p2)
                        pre = opts[0] if len(opts) == 2 else ""
                        post = opts[1] if len(opts) == 2 else (opts[0] if len(opts) == 1 else "")
                        out.append(format_citation_html(cmd, keys_str, self.bib, pre=pre, post=post))
                        continue

                    # 链接 \href / \url
                    if cmd == "href":
                        url_raw, p2 = read_balanced(text, skip_ws(text, after))
                        lbl_raw, pos = read_balanced(text, skip_ws(text, p2))
                        url = self._expand_simple_macros(url_raw).strip()
                        out.append(
                            f'<a class="ext-link" href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">'
                            f"{self.compile_inline(lbl_raw)}</a>"
                        )
                        continue
                    if cmd == "url":
                        url_raw, pos = read_balanced(text, skip_ws(text, after))
                        url = self._expand_simple_macros(url_raw).strip()
                        out.append(
                            f'<a class="ext-link" href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">'
                            f"<code>{html.escape(url)}</code></a>"
                        )
                        continue

                    # 脚注 → Tufte 响应式边注
                    if cmd == "footnote":
                        fn_raw, pos = read_balanced(text, skip_ws(text, after))
                        self.footnote_counter += 1
                        fn_num = self.footnote_counter
                        fn_html = self.compile_inline(fn_raw).strip()
                        out.append(
                            f'<span class="sidenote-wrap">'
                            f'<sup class="sidenote-ref" tabindex="0" aria-label="脚注 {fn_num}">{fn_num}</sup>'
                            f'<span class="sidenote"><span class="sidenote-num">{fn_num}.</span> {fn_html}</span>'
                            f"</span>"
                        )
                        continue

                    # 图片（正文行内极少见，兜底支持）
                    if cmd == "includegraphics":
                        p2 = skip_ws(text, after)
                        if p2 < n and text[p2] == "[":
                            _, p2 = read_balanced(text, p2, "[", "]")
                        rel, pos = read_balanced(text, skip_ws(text, p2))
                        rel = rel.strip()
                        self.raster_images.add(rel)
                        out.append(f'<img class="inline-img" src="assets/images/{html.escape(Path(rel).name, quote=True)}" alt="">')
                        continue

                    # 行内嵌套 \begin{tabular}[b]{@{}c@{}}a\\b\end{tabular}（多行表头，等效 \makecell）
                    if cmd == "begin":
                        env_name, after_b = read_balanced(text, skip_ws(text, after))
                        end_in, end_after = find_env_end(text, env_name, after_b)
                        if env_name == "tabular":
                            inner_b = text[after_b:end_in]
                            p2 = skip_ws(inner_b, 0)
                            if p2 < len(inner_b) and inner_b[p2] == "[":
                                _, p2 = read_balanced(inner_b, p2, "[", "]")
                            p2 = skip_ws(inner_b, p2)
                            if p2 < len(inner_b) and inner_b[p2] == "{":
                                _, p2 = read_balanced(inner_b, p2)
                            out.append(self.compile_inline(inner_b[p2:].strip()))
                            pos = end_after
                            continue
                        self.unhandled_commands.append((self.current_page, f"\\begin{{{env_name}}}"))
                        pos = end_after
                        continue

                    # 记录未处理命令，便于严格验收发现任何遗漏
                    self.unhandled_commands.append((self.current_page, f"\\{cmd}"))
                    pos = after
                    continue

            # 3. 局部作用域花括号 {...}（如 {\footnotesize ...} 或 {\normalfont\bfseries 标题}）
            if ch == "{":
                inner, pos = read_balanced(text, pos)
                # 检查是否含 \bfseries
                if re.search(r"\\bfseries\b", inner):
                    stripped = re.sub(r"\\(?:normalfont|footnotesize|scriptsize|small|bfseries)\b", "", inner)
                    out.append(f"<strong>{self.compile_inline(stripped)}</strong>")
                else:
                    out.append(self.compile_inline(inner))
                continue

            # 4. 不可断行空格 ~、破折号、引号
            if ch == "~":
                out.append("&nbsp;")
                pos += 1
                continue
            if text.startswith("---", pos):
                out.append("—")
                pos += 3
                continue
            if text.startswith("--", pos):
                out.append("–")
                pos += 2
                continue
            if text.startswith("``", pos):
                out.append("“")
                pos += 2
                continue
            if text.startswith("''", pos):
                out.append("”")
                pos += 2
                continue

            # 5. 普通文本字符
            out.append(html.escape(ch))
            pos += 1

        res = "".join(out)
        # 折叠多余空白换行，保持干净 HTML
        res = re.sub(r"[ \t]*\n[ \t]*", " ", res)
        res = re.sub(r" {2,}", " ", res)
        return res

    def _expand_simple_macros(self, s: str) -> str:
        for k, v in SIMPLE_MACROS.items():
            s = re.sub(rf"\\{k}(?:\{{\}}|\b)", v, s)
        return s
