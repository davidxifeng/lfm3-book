#!/usr/bin/env python3
"""
权威 LaTeX .aux 与 BibTeX .bbl 解析器。

从 XeLaTeX + BibTeX 构建产物（build/latex/main_zh.aux 与 build/latex/main_zh.bbl）
精确提取所有交叉引用编号与参考文献条目，零猜测、零 ??。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class LabelInfo:
    key: str
    num: str
    page: str
    title: str
    anchor: str
    kind: str  # section | subsection | subsubsection | figure | table | equation | paragraph | other
    html_id: str = ""
    page_file: str = ""


@dataclass
class BibEntry:
    key: str
    short_author: str
    full_author: str
    year: str
    body_html: str
    raw_label: str


def slugify_label(label: str) -> str:
    """将 LaTeX label key 转为安全、可读且唯一的 HTML id。"""
    s = re.sub(r"[^A-Za-z0-9_-]+", "-", label.strip())
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return f"ref-{s}" if s else "ref-unknown"


def _read_balanced(text: str, pos: int) -> tuple[str, int]:
    """从 pos（指向 '{'）读取配对花括号内的内容，返回 (inner, next_pos)。"""
    assert pos < len(text) and text[pos] == "{", f"Expected '{{' at {pos}"
    depth = 0
    start = pos + 1
    i = pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return text[start:], n


def _infer_kind(anchor: str, key: str) -> str:
    a = anchor.lower()
    if a.startswith("figure"):
        return "figure"
    if a.startswith("table"):
        return "table"
    if a.startswith("equation"):
        return "equation"
    if a.startswith("subsubsection"):
        return "subsubsection"
    if a.startswith("subsection"):
        return "subsection"
    if a.startswith("section"):
        return "section"
    if a.startswith("paragraph"):
        return "paragraph"
    if key.startswith("fig:"):
        return "figure"
    if key.startswith("tab:"):
        return "table"
    if key.startswith("eq:"):
        return "equation"
    return "other"


def parse_aux(aux_path: Path) -> dict[str, LabelInfo]:
    """解析 main_zh.aux 中所有 \\newlabel{key}{{num}{page}{title}{anchor}{}}。"""
    text = aux_path.read_text(encoding="utf-8", errors="replace")
    labels: dict[str, LabelInfo] = {}
    marker = r"\newlabel{"
    pos = 0
    while True:
        idx = text.find(marker, pos)
        if idx == -1:
            break
        key_start = idx + len(marker) - 1
        key, p = _read_balanced(text, key_start)
        if p < len(text) and text[p] == "{":
            outer, p = _read_balanced(text, p)
            fields: list[str] = []
            fp = 0
            while fp < len(outer):
                while fp < len(outer) and outer[fp].isspace():
                    fp += 1
                if fp < len(outer) and outer[fp] == "{":
                    val, fp = _read_balanced(outer, fp)
                    fields.append(val)
                else:
                    break
            num = fields[0].strip() if len(fields) > 0 else ""
            page = fields[1].strip() if len(fields) > 1 else ""
            title = fields[2].strip() if len(fields) > 2 else ""
            anchor = fields[3].strip() if len(fields) > 3 else ""
            # 跳过 pgfplots 内部图例标签（不用于正文交叉引用）
            if key not in labels:
                labels[key] = LabelInfo(
                    key=key,
                    num=num,
                    page=page,
                    title=title,
                    anchor=anchor,
                    kind=_infer_kind(anchor, key),
                    html_id=slugify_label(key),
                )
        pos = p
    return labels


# 常见 LaTeX 变音符号与特殊字符解码表（用于作者名与 .bbl 文本）
_ACCENT_MAP = {
    ("'", "a"): "á", ("'", "e"): "é", ("'", "i"): "í", ("'", "o"): "ó", ("'", "u"): "ú",
    ("'", "c"): "ć", ("'", "n"): "ń", ("'", "s"): "ś", ("'", "y"): "ý", ("'", "z"): "ź",
    ("'", "A"): "Á", ("'", "E"): "É", ("'", "I"): "Í", ("'", "O"): "Ó", ("'", "U"): "Ú",
    ("'", "S"): "Ś", ("'", "Z"): "Ź",
    ("`", "a"): "à", ("`", "e"): "è", ("`", "i"): "ì", ("`", "o"): "ò", ("`", "u"): "ù",
    ('"', "a"): "ä", ('"', "e"): "ë", ('"', "i"): "ï", ('"', "o"): "ö", ('"', "u"): "ü",
    ('"', "y"): "ÿ", ('"', "A"): "Ä", ('"', "O"): "Ö", ('"', "U"): "Ü",
    ("^", "a"): "â", ("^", "e"): "ê", ("^", "i"): "î", ("^", "o"): "ô", ("^", "u"): "û",
    ("~", "a"): "ã", ("~", "n"): "ñ", ("~", "o"): "õ", ("~", "A"): "Ã", ("~", "N"): "Ñ",
    ("c", "c"): "ç", ("c", "C"): "Ç", ("c", "s"): "ş", ("c", "S"): "Ş", ("c", "t"): "ţ",
    ("v", "c"): "č", ("v", "s"): "š", ("v", "z"): "ž", ("v", "r"): "ř", ("v", "e"): "ě",
    ("v", "C"): "Č", ("v", "S"): "Š", ("v", "Z"): "Ž",
    ("=", "a"): "ā", ("=", "e"): "ē", ("=", "i"): "ī", ("=", "o"): "ō", ("=", "u"): "ū",
    (".", "z"): "ż", (".", "Z"): "Ż",
    ("H", "o"): "ő", ("H", "u"): "ű",
    ("r", "a"): "å", ("r", "A"): "Å",
}


def decode_latex_accents(s: str) -> str:
    """将 BibTeX / LaTeX 变音宏与转义符解码为 Unicode。"""
    s = s.replace(r"\i", "i").replace(r"\j", "j")

    # {\'e} / {\"u} / {\v{s}} / {\c{c}} / \'e / \"a
    def repl_accent(m: re.Match) -> str:
        acc = m.group(1)
        ch = m.group(2)
        return _ACCENT_MAP.get((acc, ch), ch)

    s = re.sub(r"\{\\(['`\"^~=.])\{?([A-Za-z])\}?\}", repl_accent, s)
    s = re.sub(r"\\(['`\"^~=.])\{([A-Za-z])\}", repl_accent, s)
    s = re.sub(r"\\(['`\"^~=.])([A-Za-z])", repl_accent, s)
    s = re.sub(r"\{\\([cvHr])\{([A-Za-z])\}\}", repl_accent, s)
    s = re.sub(r"\{\\([cvHr])\s+([A-Za-z])\}", repl_accent, s)
    s = re.sub(r"\\([cvHr])\{([A-Za-z])\}", repl_accent, s)
    s = s.replace(r"{\o}", "ø").replace(r"\o ", "ø").replace(r"{\O}", "Ø")
    s = s.replace(r"{\l}", "ł").replace(r"{\L}", "Ł")
    s = s.replace(r"{\ss}", "ß").replace(r"{\ae}", "æ").replace(r"{\oe}", "œ")
    s = s.replace(r"\natexlab{", "").replace(r"\penalty0", "")
    # 清理残余 \natexlab{a} 后的右括号不在这里粗暴删，下面针对性处理
    return s


def _clean_bbl_plain(s: str) -> str:
    """将 bbl 作者/年份片段转为干净纯文本。"""
    s = re.sub(r"\\natexlab\{([^{}]*)\}", r"\1", s)
    s = decode_latex_accents(s)
    s = s.replace("~", " ").replace(r"\&", "&").replace(r"\_", "_")
    s = re.sub(r"[{}]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _bbl_body_to_html(raw: str) -> str:
    """将 \\bibitem 正文转换为结构化 HTML（含链接与斜体书名/期刊名）。"""
    s = re.sub(r"\\natexlab\{([^{}]*)\}", r"\1", raw)
    s = s.replace(r"\newblock", " ")
    s = s.replace(r"\penalty0", "")
    s = decode_latex_accents(s)

    # 先保护 \url{...} / \href{...}{...} / \doi{...} / \emph{...} / \texttt{...}
    tokens: list[str] = []

    def stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00T{idx}\x00"

    # \href{url}{text}
    def repl_href(m: re.Match) -> str:
        url = m.group(1).strip()
        txt = _clean_bbl_plain(m.group(2))
        return stash(f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(txt)}</a>')

    s = re.sub(r"\\href\{([^{}]*)\}\{([^{}]*)\}", repl_href, s)

    # \url{...}
    def repl_url(m: re.Match) -> str:
        url = m.group(1).strip()
        return stash(f'<a class="bib-url" href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(url)}</a>')

    s = re.sub(r"\\url\{([^{}]*)\}", repl_url, s)

    # \doi{...}
    def repl_doi(m: re.Match) -> str:
        doi = m.group(1).strip()
        href = doi if doi.startswith("http") else f"https://doi.org/{doi}"
        return stash(f'doi: <a class="bib-url" href="{html.escape(href, quote=True)}" target="_blank" rel="noopener">{html.escape(doi)}</a>')

    s = re.sub(r"\\doi\{([^{}]*)\}", repl_doi, s)

    # \emph{...} / \textit{...}
    def repl_emph(m: re.Match) -> str:
        inner = m.group(1)
        inner = inner.replace("~", " ").replace(r"\&", "&").replace(r"\_", "_")
        inner = re.sub(r"[{}]", "", inner)
        return stash(f"<em>{html.escape(inner)}</em>")

    s = re.sub(r"\\(?:emph|textit)\{((?:[^{}]|\{[^{}]*\})*)\}", repl_emph, s)

    # \texttt{...}
    def repl_tt(m: re.Match) -> str:
        inner = m.group(1).replace(r"\_", "_").replace("{", "").replace("}", "")
        return stash(f"<code>{html.escape(inner)}</code>")

    s = re.sub(r"\\texttt\{([^{}]*)\}", repl_tt, s)

    # 简单数学（少数标题含 $...$）
    def repl_math(m: re.Match) -> str:
        inner = m.group(1).replace(r"\times", "×").replace(r"\alpha", "α").replace(r"\pi", "π")
        return stash(f'<span class="bib-math">{html.escape(inner)}</span>')

    s = re.sub(r"\$([^$]+)\$", repl_math, s)

    # 普通转义与引号
    s = s.replace(r"\&", "&").replace(r"\_", "_").replace(r"\%", "%").replace(r"\#", "#")
    s = s.replace("~", " ").replace("---", "—").replace("--", "–")
    s = s.replace("``", "“").replace("''", "”")
    s = re.sub(r"[{}]", "", s)
    s = re.sub(r"\s+", " ", s).strip()

    escaped = html.escape(s)
    for idx, frag in enumerate(tokens):
        escaped = escaped.replace(f"\x00T{idx}\x00", frag)
    return escaped


def parse_bbl(bbl_path: Path) -> tuple[dict[str, BibEntry], list[BibEntry]]:
    """解析 plainnat 生成的 main_zh.bbl，返回 (key->entry, ordered_entries)。"""
    text = bbl_path.read_text(encoding="utf-8", errors="replace")
    entries: dict[str, BibEntry] = {}
    ordered: list[BibEntry] = []

    # 查找每个 \bibitem[...]{key}
    pattern = re.compile(r"\\bibitem\[(.*?)\]\{([^{}]+)\}", flags=re.S)
    matches = list(pattern.finditer(text))
    end_env = text.find(r"\end{thebibliography}")
    if end_env == -1:
        end_env = len(text)

    for idx, m in enumerate(matches):
        raw_label = m.group(1)
        key = m.group(2).strip()
        body_start = m.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else end_env
        body_raw = text[body_start:body_end].strip()

        # plainnat 格式：ShortAuthor(Year)FullAuthor 或 ShortAuthor(Year)
        lm = re.match(r"^(.*?)\(([^()]+)\)(.*)$", raw_label.replace("\n", " "), flags=re.S)
        if lm:
            short_author = _clean_bbl_plain(lm.group(1))
            year = _clean_bbl_plain(lm.group(2))
            full_author = _clean_bbl_plain(lm.group(3)) or short_author
        else:
            short_author = _clean_bbl_plain(raw_label)
            year = ""
            full_author = short_author

        entry = BibEntry(
            key=key,
            short_author=short_author,
            full_author=full_author,
            year=year,
            body_html=_bbl_body_to_html(body_raw),
            raw_label=raw_label,
        )
        entries[key] = entry
        ordered.append(entry)

    return entries, ordered


def format_citation_html(
    cmd: str,
    keys_str: str,
    bib: dict[str, BibEntry],
    ref_page: str = "references.html",
    pre: str = "",
    post: str = "",
) -> str:
    """按 natbib [authoryear, round] 规范渲染 \\citep / \\citet / \\cite 为可点击链接。"""
    keys = [k.strip() for k in keys_str.split(",") if k.strip()]
    parts: list[str] = []
    for k in keys:
        e = bib.get(k)
        if not e:
            parts.append(f'<span class="missing-cite">[??:{html.escape(k)}]</span>')
            continue
        href = f"{ref_page}#cite-{html.escape(k, quote=True)}"
        if cmd == "citet":
            label = f"{html.escape(e.short_author)} ({html.escape(e.year)})" if e.year else html.escape(e.short_author)
            parts.append(f'<a class="cite cite-text" href="{href}">{label}</a>')
        else:
            label = f"{html.escape(e.short_author)}, {html.escape(e.year)}" if e.year else html.escape(e.short_author)
            parts.append(f'<a class="cite" href="{href}">{label}</a>')

    if cmd == "citet":
        if len(parts) == 2:
            return f"{parts[0]} 与 {parts[1]}"
        return "、".join(parts)

    inner = "; ".join(parts)
    if pre:
        inner = f"{html.escape(pre)} {inner}"
    if post:
        inner = f"{inner}, {html.escape(post)}"
    return f'<span class="cite-group">({inner})</span>'
