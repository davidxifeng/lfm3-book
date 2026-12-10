#!/usr/bin/env python3
r"""
LFM3 技术报告中文翻译质量自动审计脚本。

检查维度：
  1. 结构一致性：\label, \ref, \eqref, \citep, \citet, \cite, \includegraphics,
     \url, \href, 自定义模型宏 (\base/\lfmtext/\lfmvl/\lfmaudio/\lfmomni),
     以及 \input 路径重写（zh/ 前缀与共享纯数据文件例外）。
  2. 环境与括号平衡：花括号 {} 平衡（忽略注释与 verbatim）、\begin{...}/\end{...}
     匹配且数量一致、verbatim 环境逐字一致。
  3. 数值与指标一致性：提取关键数值（浮点数、带 K/M/B/T 单位、百分比、倍率、
     表格单元格纯数字）与英文源逐一比对，防止译文窜改实验数据。
  4. 译文质量与语法安全：检测 Markdown 代码块泄漏、翻译元话术、未翻译长英文句、
     中文标点混入 LaTeX 命令参数或数学模式。
  5. 编译日志审计（--log）：检测 LaTeX Error、Undefined control sequence、
     未定义引用（??）、缺失字符（Missing character）及严重 Overfull \hbox。

用法：
  python3 scripts/qa_check.py zh/sections/introduction.tex [...]
  python3 scripts/qa_check.py --all
  python3 scripts/qa_check.py --all --log build/latex/main_zh.log
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ZH_ROOT = ROOT / "zh"

SHARED_RAW_TABLES = {
    "tables/gpu_text_plot",
    "tables/gpu_vl_plot",
    "tables/lat_text_0",
    "tables/lat_text_1",
    "tables/lat_vl_0",
    "tables/lat_vl_1",
}

MODEL_MACROS = [
    r"\base",
    r"\lfmtext",
    r"\lfmvl",
    r"\lfmaudio",
    r"\lfmomni",
]

CJK_PUNCT = "，。；：？！（）《》、“”‘’【】—"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 翻译泄漏话术 / Markdown 围栏
LEAK_PATTERNS = [
    (re.compile(r"^\s*```", re.M), "检测到 Markdown 代码围栏 ```"),
    (re.compile(r"(?:以下是|翻译如下|译文如下|注：本段|以下是中文翻译)"), "检测到翻译元说明文字"),
]

# 允许保留较多英文的纯表/纯图/参考文献列表文件
LOW_CJK_EXEMPT = {
    "figures/embodied_style.tex",
    "tables/gpu_text_table.tex",
    "tables/gpu_vl_table.tex",
    "tables/edge_text.tex",
    "tables/edge_text_long.tex",
    "tables/edge_audio.tex",
    "tables/d1_main.tex",
    "tables/d1_vision.tex",
    "tables/vl_full_a.tex",
    "tables/vl_full_b.tex",
    "tables/omni_radar_table.tex",
    "floats/tab_vl_full_a.tex",
    "floats/tab_vl_full_b.tex",
    "floats/tab_d1_vision.tex",
    "floats/tab_gpu_text_full.tex",
    "floats/tab_gpu_vl_full.tex",
    "floats/fig_omni_radar.tex",
    "floats/tab_codec_tts.tex",
}


def strip_comments(text: str) -> str:
    """移除未转义 % 之后的 LaTeX 行注释（保留 verbatim 块内原样）。"""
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
        # 查找第一个未转义的 %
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


def extract_verbatims(text: str) -> list[str]:
    return re.findall(r"\\begin\{verbatim\}.*?\\end\{verbatim\}", text, flags=re.S)


def strip_verbatims(text: str) -> str:
    return re.sub(r"\\begin\{verbatim\}.*?\\end\{verbatim\}", "", text, flags=re.S)


def extract_cmd_args(text: str, cmd: str) -> Counter:
    # 匹配 \cmd[opt]{arg} 或 \cmd{arg}
    pat = re.compile(rf"\\{cmd}(?:\[[^\]]*\])*\{{([^{{}}]+)\}}")
    items: list[str] = []
    for m in pat.finditer(text):
        val = m.group(1).strip()
        if cmd in ("cite", "citep", "citet", "citealp", "citealt"):
            for k in val.split(","):
                items.append(k.strip())
        else:
            items.append(val)
    return Counter(items)


def extract_envs(text: str) -> tuple[list[str], list[str]]:
    begins = re.findall(r"\\begin\{([^{}]+)\}", text)
    ends = re.findall(r"\\end\{([^{}]+)\}", text)
    return begins, ends


def check_brace_balance(text: str) -> int:
    """返回未闭合花括号差值（0 表示完全平衡），跳过转义字符。"""
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return depth
        i += 1
    return depth


def extract_numeric_tokens(text: str) -> Counter:
    """提取实验数值：小数、带 K/M/B/T/Hz/kHz/GB/MB/ms/s/% 单位的数字，以及表格中独立数值。"""
    # 去掉颜色/尺寸/TikZ 坐标样式干扰？不，坐标点也绝不能错！
    # 提取所有包含小数点或逗号千分位或科学单位的数字（避免中文一二三影响）
    cleaned = strip_verbatims(strip_comments(text))
    # 移除 \label / \ref / \cite / \includegraphics / \href{url} 以及纯排版伸缩参数 \arraystretch 里的数字
    cleaned = re.sub(
        r"\\(?:label|ref|eqref|cite[pt]?|includegraphics(?:\[[^\]]*\])?|href|url)\{[^{}]*\}",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\\renewcommand\{\\arraystretch\}\{[^{}]*\}", "", cleaned)
    nums = re.findall(r"(?<![A-Za-z_])(\d+(?:,\d{3})*(?:\.\d+)?)(?![A-Za-z_])", cleaned)
    # 过滤掉极小的序数/自然语言常见小整数（如 1-9 在中文可能写成“一”或“两个”），重点严查小数、千分位和 >= 10 的数字
    significant = [
        x.replace(",", "")
        for x in nums
        if ("." in x or "," in x or len(x) >= 2)
    ]
    return Counter(significant)


def check_cjk_in_sensitive_contexts(text: str) -> list[str]:
    issues: list[str] = []
    cleaned = strip_verbatims(strip_comments(text))

    # 1. LaTeX 关键命令参数中不应含全角标点
    for cmd in ("label", "ref", "eqref", "cite", "citep", "citet", "includegraphics", "input", "url", "href"):
        for m in re.finditer(rf"\\{cmd}(?:\[[^\]]*\])*\{{([^{{}}]+)\}}", cleaned):
            arg = m.group(1)
            if any(p in arg for p in CJK_PUNCT):
                issues.append(f"\\{cmd}{{{arg}}} 中包含中文全角标点")

    # 2. 行内数学公式 $...$ 中不应含中文全角标点（允许 \text{...} 中的中文）
    for m in re.finditer(r"(?<!\\)\$(?!\$)(.+?)(?<!\\)\$", cleaned, flags=re.S):
        expr = re.sub(r"\\text\{[^{}]*\}", "", m.group(1))
        bad = [p for p in CJK_PUNCT if p in expr]
        if bad:
            snippet = m.group(0)[:60].replace("\n", " ")
            issues.append(f"数学公式中含全角标点 {''.join(set(bad))}: {snippet}")

    # 3. 检查裸露未转义的 % 造成意外截断（不检查合法注释），检查裸露中文引号或非法 \ref 前缺波浪号以外的问题
    return issues


def check_untranslated_english(src_text: str, dst_text: str, rel: str) -> list[str]:
    issues: list[str] = []
    if rel in LOW_CJK_EXEMPT:
        return issues

    dst_clean = strip_verbatims(strip_comments(dst_text))
    # 移除所有 LaTeX 命令、数学公式、URL、TikZ 节点样式
    prose = re.sub(r"\\(?:cite[pt]?|ref|eqref|label|input|includegraphics|href|url|texttt|definecolor|colorlet)\*?(?:\[[^\]]*\])*\{[^{}]*\}", " ", dst_clean)
    prose = re.sub(r"\\begin\{(?:tikzpicture|groupplot|tabular|tabularx|verbatim)\}.*?\\end\{(?:tikzpicture|groupplot|tabular|tabularx|verbatim)\}", " ", prose, flags=re.S)
    prose = re.sub(r"\$.*?\$", " ", prose, flags=re.S)
    prose = re.sub(r"\\[A-Za-z@]+\*?(?:\[[^\]]*\])?", " ", prose)

    # 连续 >= 14 个纯英文小写/普通词（典型漏翻整句）
    # 排除附录参考文献列表 app:benchrefs 里的 benchmark/citation 罗列
    if rel != "sections/appendix.tex":
        for m in re.finditer(r"\b([A-Za-z]{2,}(?:\s+[a-z]{2,}){11,})\b", prose):
            snippet = m.group(0)[:90]
            issues.append(f"疑似存在未翻译长英文片段: \"{snippet}...\"")

    # 若源文包含不少英文散文，译文应当包含中文字符
    if len(prose.strip()) > 120 and len(CJK_RE.findall(dst_clean)) < 10:
        issues.append("译文中中文字符过少，疑似未完成翻译")

    return issues


def check_input_rewrites(src_clean: str, dst_clean: str) -> list[str]:
    issues: list[str] = []
    src_inputs = extract_cmd_args(src_clean, "input")
    dst_inputs = extract_cmd_args(dst_clean, "input")

    expected: Counter = Counter()
    for path, count in src_inputs.items():
        norm = path[:-4] if path.endswith(".tex") else path
        if norm in SHARED_RAW_TABLES:
            expected[norm] += count
        elif norm.startswith(("floats/", "tables/", "figures/", "sections/")):
            expected[f"zh/{norm}"] += count
        else:
            expected[norm] += count

    actual: Counter = Counter()
    for path, count in dst_inputs.items():
        norm = path[:-4] if path.endswith(".tex") else path
        actual[norm] += count

    if expected != actual:
        missing = expected - actual
        extra = actual - expected
        if missing:
            issues.append(f"\\input 路径缺失或未改为 zh/ 前缀: {dict(missing)}")
        if extra:
            issues.append(f"\\input 路径多出或错误: {dict(extra)}")
    return issues


def check_file_pair(src_path: Path, dst_path: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    rel = src_path.relative_to(ROOT).as_posix()

    if not dst_path.exists():
        errors.append(f"译文文件不存在: {dst_path.relative_to(ROOT)}")
        return errors, warnings

    src_text = src_path.read_text(encoding="utf-8")
    dst_text = dst_path.read_text(encoding="utf-8")

    # 1. 泄漏检查
    for pat, msg in LEAK_PATTERNS:
        if pat.search(dst_text):
            errors.append(msg)

    # 2. verbatim 逐字一致
    src_verbs = extract_verbatims(src_text)
    dst_verbs = extract_verbatims(dst_text)
    if src_verbs != dst_verbs:
        errors.append(f"verbatim 代码块不一致（源 {len(src_verbs)} 个，译 {len(dst_verbs)} 个）")

    src_clean = strip_verbatims(strip_comments(src_text))
    dst_clean = strip_verbatims(strip_comments(dst_text))

    # 3. 花括号平衡
    bal = check_brace_balance(dst_clean)
    if bal != 0:
        errors.append(f"LaTeX 花括号不平衡（净差值 {bal}）")

    # 4. 环境匹配与数量一致
    src_b, src_e = extract_envs(src_clean)
    dst_b, dst_e = extract_envs(dst_clean)
    if Counter(dst_b) != Counter(dst_e):
        errors.append(f"译文 \\begin/\\end 环境不匹配: begin={dict(Counter(dst_b)-Counter(dst_e))}, end={dict(Counter(dst_e)-Counter(dst_b))}")
    if Counter(src_b) != Counter(dst_b):
        errors.append(f"环境集合与原文不一致: 缺失={dict(Counter(src_b)-Counter(dst_b))}, 多出={dict(Counter(dst_b)-Counter(src_b))}")

    # 5. 关键命令参数一致性
    for cmd in ("label", "ref", "eqref", "cite", "citep", "citet", "includegraphics", "url"):
        sc = extract_cmd_args(src_clean, cmd)
        dc = extract_cmd_args(dst_clean, cmd)
        if sc != dc:
            missing = sc - dc
            extra = dc - sc
            errors.append(f"\\{cmd} 不一致: 缺失={dict(missing)}, 多出={dict(extra)}")

    # 6. \input 重写检查
    errors.extend(check_input_rewrites(src_clean, dst_clean))

    # 7. 模型自定义宏计数一致
    for macro in MODEL_MACROS:
        sc_n = len(re.findall(re.escape(macro) + r"(?![A-Za-z])", src_clean))
        dc_n = len(re.findall(re.escape(macro) + r"(?![A-Za-z])", dst_clean))
        if sc_n != dc_n:
            warnings.append(f"宏 {macro} 出现次数不一致（源 {sc_n}，译 {dc_n}）")

    # 8. 敏感上下文全角标点检查
    errors.extend(check_cjk_in_sensitive_contexts(dst_text))

    # 9. 数值完整性检查（表格文件作为硬错误，正文作为警告/错误）
    src_nums = extract_numeric_tokens(src_text)
    dst_nums = extract_numeric_tokens(dst_text)
    if src_nums != dst_nums:
        missing = dict(src_nums - dst_nums)
        extra = dict(dst_nums - src_nums)
        msg = f"数值差异: 缺失={missing}, 多出={extra}"
        if rel.startswith(("tables/", "floats/tab_")):
            errors.append(msg)
        else:
            warnings.append(msg)

    # 10. 未翻译片段检测
    warnings.extend(check_untranslated_english(src_text, dst_text, rel))

    return errors, warnings


def audit_log(log_path: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if not log_path.exists():
        warnings.append(f"编译日志不存在（尚未编译）: {log_path}")
        return errors, warnings

    text = log_path.read_text(encoding="utf-8", errors="replace")

    for m in re.finditer(r"^! .+$", text, flags=re.M):
        errors.append(f"LaTeX 编译错误: {m.group(0)}")

    undef_refs = re.findall(r"LaTeX Warning: Reference `([^']+)' on page \d+ undefined", text)
    if undef_refs:
        errors.append(f"未定义引用 ({len(undef_refs)}): {sorted(set(undef_refs))[:10]}")

    undef_cites = re.findall(r"Package natbib Warning: Citation `([^']+)' on page \d+ undefined", text)
    if undef_cites:
        errors.append(f"未定义文献引用 ({len(undef_cites)}): {sorted(set(undef_cites))[:10]}")

    missing_chars = re.findall(r"Missing character: There is no (.+)", text)
    if missing_chars:
        errors.append(f"缺失字形 ({len(missing_chars)}): {missing_chars[:5]}")

    severe_overfull = []
    for m in re.finditer(r"Overfull \\hbox \((\d+(?:\.\d+)?)pt too wide\)", text):
        pt = float(m.group(1))
        if pt >= 20.0:
            severe_overfull.append(pt)
    if severe_overfull:
        warnings.append(
            f"严重 Overfull \\hbox (>=20pt) 共 {len(severe_overfull)} 处，最大 {max(severe_overfull):.1f}pt"
        )

    return errors, warnings


def resolve_pair(arg: str) -> tuple[Path, Path]:
    p = Path(arg)
    if not p.is_absolute():
        p = ROOT / p
    rel = p.relative_to(ROOT)
    parts = rel.parts
    if parts and parts[0] == "zh":
        src = ROOT / Path(*parts[1:])
        dst = p
    else:
        src = p
        dst = ZH_ROOT / rel
    return src, dst


def main() -> int:
    parser = argparse.ArgumentParser(description="LFM3 中文翻译自动质检工具")
    parser.add_argument("files", nargs="*", help="待检文件路径（原路径或 zh/ 路径均可）")
    parser.add_argument("--all", action="store_true", help="检查所有待翻译文件")
    parser.add_argument("--log", type=Path, help="附加审计 XeLaTeX 编译日志")
    parser.add_argument("--strict-warnings", action="store_true", help="将警告也视为失败")
    args = parser.parse_args()

    pairs: list[tuple[Path, Path]] = []
    if args.all:
        for d in ("sections", "floats", "tables", "figures"):
            for src in sorted((ROOT / d).glob("*.tex")):
                rel = src.relative_to(ROOT).as_posix()
                norm = rel[:-4]
                if norm in SHARED_RAW_TABLES:
                    continue
                pairs.append((src, ZH_ROOT / rel))
    else:
        for f in args.files:
            pairs.append(resolve_pair(f))

    if not pairs and not args.log:
        parser.print_help()
        return 2

    total_errors = 0
    total_warnings = 0

    for src, dst in pairs:
        errs, warns = check_file_pair(src, dst)
        rel = dst.relative_to(ROOT).as_posix()
        if errs or warns:
            status = "FAIL" if errs else "WARN"
            print(f"[{status}] {rel}")
            for e in errs:
                print(f"  ERROR: {e}")
            for w in warns:
                print(f"  WARN : {w}")
        else:
            print(f"[PASS] {rel}")
        total_errors += len(errs)
        total_warnings += len(warns)

    if args.log:
        log_path = args.log if args.log.is_absolute() else ROOT / args.log
        lerrs, lwarns = audit_log(log_path)
        if lerrs or lwarns:
            print(f"[LOG ] {log_path.relative_to(ROOT)}")
            for e in lerrs:
                print(f"  ERROR: {e}")
            for w in lwarns:
                print(f"  WARN : {w}")
        else:
            print(f"[PASS] {log_path.relative_to(ROOT)}")
        total_errors += len(lerrs)
        total_warnings += len(lwarns)

    print(f"\n汇总：检查 {len(pairs)} 个文件，错误 {total_errors}，警告 {total_warnings}")
    if total_errors > 0 or (args.strict_warnings and total_warnings > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
