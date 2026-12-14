"""Validate paragraph TeX and compile an independently rebuildable source bundle."""

import json
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf

from ..body_text import HAN
from . import tex_quality
from .layout import FORMULA_NUMBER
from .tex_source import ENCODING_ISSUE, display_fraction_regions, figure_boxes, source_lines

PREAMBLE = r"""\documentclass[UTF8,fontset=fandol]{ctexart}
% Prefer embedded TrueType CJK fonts on Windows for readers without Adobe-GB1 resources.
\IfFontExistsTF{SimSun}{%
  \IfFontExistsTF{SimHei}{%
    \setCJKmainfont[BoldFont=SimHei]{SimSun}
    \setCJKsansfont{SimHei}
    \setCJKmonofont{SimSun}
    \setCJKfamilyfont{zhsong}[BoldFont=SimHei]{SimSun}
    \setCJKfamilyfont{zhhei}{SimHei}
  }{}%
}{}
\usepackage[a4paper,margin=25mm]{geometry}
\usepackage{amsmath,amssymb,graphicx,longtable,array,needspace,xurl,hyperref}
\hypersetup{unicode,colorlinks=true,urlcolor=blue,linkcolor=blue}
\setlength{\emergencystretch}{3em}
\setlength{\parindent}{2em}
"""
MARKER = re.compile(r"\[\[LWX*\d{4,}\]\]")
HINT = re.compile(r"(\[\[LWX*\d{4,}\]\])\s*⟪([^⟪⟫]+)⟫")
COMMAND = re.compile(r"\\([a-zA-Z]+|[^\n])")
TEXT_COMMANDS = frozenset({"emph", "textbf", "textit", "texttt", "underline", "textasciitilde",
                           "textasciicircum", "textbackslash", "ldots", "dots", "%", "&", "#", "$", "_", "{", "}"})
CHARS = {"\\": r"\textbackslash{}", "%": r"\%", "&": r"\&", "#": r"\#", "$": r"\$", "_": r"\_",
         "{": r"\{", "}": r"\}", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}"}
MATH_CHARS = {
    "−": "-", "×": r"\times", "÷": r"\div", "±": r"\pm", "∓": r"\mp",
    "≤": r"\le", "≥": r"\ge", "≠": r"\ne", "≃": r"\simeq", "≈": r"\approx", "∼": r"\sim",
    "∝": r"\propto", "≡": r"\equiv", "∞": r"\infty", "∑": r"\sum", "∏": r"\prod", "∫": r"\int",
    "∈": r"\in", "∉": r"\notin", "∂": r"\partial", "∇": r"\nabla", "∅": r"\varnothing",
    "∩": r"\cap", "∪": r"\cup", "⊂": r"\subset", "⊆": r"\subseteq", "⊃": r"\supset", "⊇": r"\supseteq",
    "≽": r"\succeq", "≼": r"\preceq", "≺": r"\prec", "≻": r"\succ", "⇒": r"\implies",
    "¬": r"\neg", "∧": r"\land", "∨": r"\lor", "⋏": r"\curlywedge", "·": r"\cdot", "⋅": r"\cdot",
    "→": r"\to", "←": r"\leftarrow", "↔": r"\leftrightarrow", "′": r"\prime", "″": r"\prime\prime",
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta", "ε": r"\epsilon", "ɛ": r"\varepsilon",
    "ζ": r"\zeta", "η": r"\eta", "θ": r"\theta", "ι": r"\iota", "κ": r"\kappa", "λ": r"\lambda",
    "μ": r"\mu", "µ": r"\mu", "ν": r"\nu", "ξ": r"\xi", "ο": "o", "π": r"\pi", "ρ": r"\rho",
    "σ": r"\sigma", "τ": r"\tau", "υ": r"\upsilon", "φ": r"\phi", "χ": r"\chi", "ψ": r"\psi",
    "ω": r"\omega", "Γ": r"\Gamma", "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda", "Ξ": r"\Xi",
    "Π": r"\Pi", "Σ": r"\Sigma", "Υ": r"\Upsilon", "Φ": r"\Phi", "Ψ": r"\Psi", "Ω": r"\Omega",
    "ℕ": r"\mathbb{N}", "ℤ": r"\mathbb{Z}", "ℝ": r"\mathbb{R}", "ℚ": r"\mathbb{Q}",
}
ISSUE_MESSAGES = {
    "GLYPH_LOSS": "部分原文字形无法从 PDF 唯一恢复，请核对原页。",
    "FORMULA_TRUNCATED": "公式边界或定界符有疑点，请核对原页。",
    "FORMULA_STRUCTURE_UNCERTAIN": "公式的符号、上下标或分行结构需对照原页确认。",
    "TABLE_GRID_UNCERTAIN": "表格的跨列标题、续行或单元格边界需对照原页确认。",
    "FIGURE_CROP_UNCERTAIN": "图片裁切范围未能确定，请核对原页。",
    "ORDER_UNCERTAIN": "原页阅读顺序需确认。",
    "CONTINUATION_UNCERTAIN": "原文段落的续行或跨栏边界需确认。",
    "SECTION_BOUNDARY_UNCERTAIN": "章节边界需确认。",
    "TEXT_GAP": "PDF 页含无法直接提取的文字。",
    "REFERENCE_BOUNDARY_UNCERTAIN": "参考文献条目边界需确认。",
    "MISSING_TRANSLATION": "此段译文尚未保存。",
    "DUPLICATE_PARAGRAPH": "源段落 ID 重复。",
    "UNKNOWN_PARAGRAPH": "译文段落无法映射到原文。",
    "INVALID_FRAGMENT": "段落的 TeX 或原文标记有误。",
    "ASSET_MISSING": "图片素材缺失或裁切失败。",
    "COMPILE_FAILED": "XeLaTeX 编译失败，详见日志。",
    "TYPESET_GLYPH_LOSS": "排版字体缺少字形，请查看编译日志并核对 PDF。",
    "TERM_MISMATCH": "译文未包含当前术语表的对应译名，请核对。",
    "REPEATED_BODY": "两段不同原文返回了相同的长译文，请核对后重新编译。",
    "NEW_NUMBER": "译文新增了数字，请核对其含义和单位。",
    "REFERENCE_SEQUENCE": "参考文献的编号或次序存在疑点，请核对原文。",
    "FORMULA_CONTINUITY": "原版任务在同一数学表达内分段。请按原页合并核对后再确认。",
}


class TexCompileError(ValueError):
    pass


def safe_text(text, *, render_math=True):
    result = []
    for char in (text or "").replace("\u00ad", ""):
        if ENCODING_ISSUE.fullmatch(char):
            result.append("【待核】")
        elif render_math and char in MATH_CHARS:
            value = MATH_CHARS[char]
            if char in "′″":
                value = "{}^{" + value + "}"
            result.append(r"\(" + value + r"\)")
        else:
            result.append(CHARS.get(char, char))
    return "".join(result)


def sanitize_fragment(item, tex, *, chinese=True):
    if not isinstance(tex, str) or not tex.strip() or len(tex) > 48000:
        raise ValueError("空段落或 TeX 片段过长")
    tex = tex.strip()
    if ENCODING_ISSUE.search(tex) or "^^" in tex or re.search(r"(?m)^\s*\x60{3}", tex):
        raise ValueError("TeX 片段包含不可接受的字符")
    markers = item.get("markers", {})

    def remove_hint(match):
        original = "".join(part["text"] for part in markers.get(match[1], []))
        return match[1] if re.sub(r"\s+", "", original) == re.sub(r"\s+", "", match[2]) else match[0]

    tex = HINT.sub(remove_hint, tex)
    if Counter(MARKER.findall(tex)) != Counter(markers.keys()) or "⟪" in tex or "⟫" in tex:
        raise ValueError("段落的公式、引用、数字或单位标记缺失或重复")
    if chinese and not HAN.search(MARKER.sub("", tex)):
        raise ValueError("段落缺少中文译文")
    if any(match[1] not in TEXT_COMMANDS for match in COMMAND.finditer(tex)) or tex.endswith("\\"):
        raise ValueError("只接受段内排版命令，原文公式通过标记恢复")
    depth = 0
    plain = COMMAND.sub("", tex)
    for character in plain:
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        if not 0 <= depth <= 24: raise ValueError("段落 TeX 分组无效")
    if depth: raise ValueError("段落 TeX 分组未闭合")
    # Print punctuation which appeared outside a command as ordinary text.
    tokens = re.split(r"(\\(?:[A-Za-z]+|[^\n]))", tex)
    return "".join(token if index % 2 else "".join(CHARS.get(c, c) if c not in "{}" else c for c in token)
                   for index, token in enumerate(tokens))


def deduplicate_markers(item, text):
    """Remove an identical numeric or acronym hint beside a protected token."""
    for marker, parts in item.get("markers", {}).items():
        literal = "".join(part["text"] for part in parts)
        if not re.fullmatch(r"\d+(?:[.,]\d+)*%?|[A-Z][A-Z0-9-]{1,}", literal): continue
        token = re.escape(marker)
        exact = re.escape(literal).replace("%", r"\\?%")
        text = re.sub(token + r"[ \t]*" + exact + r"(?![A-Za-z0-9%])", marker, text)
        text = re.sub(r"(?<![A-Za-z0-9%])" + exact + r"[ \t]*" + token, marker, text)
    return text


def validate_fragment(item, tex):
    if item["kind"] == "formula": return validate_math_override(tex)
    return sanitize_fragment(item, deduplicate_markers(item, tex))


def validate_math_override(tex):
    commands = {"frac", "dfrac", "tfrac", "sqrt", "mathrm", "mathbf", "mathit", "mathcal", "mathbb",
                "log", "exp", "sin", "cos", "tan", "lim", "sup", "min", "max", "cdot", "left", "right",
                "vec", "overline", "bar", "hat", "tilde", "widehat", "widetilde", "dot", "ddot", "sum",
                "int", "prod", "limits", "ldots", "cdots", "text", "square", "operatorname",
                ",", "!", ";", ":", "{", "}", " ", "|"}
    commands.update(match[1] for value in MATH_CHARS.values() for match in COMMAND.finditer(value))
    tex = tex.strip() if isinstance(tex, str) else ""
    if not tex or len(tex) > 12000 or "^^" in tex or ENCODING_ISSUE.search(tex):
        raise ValueError("请输入有效的段内数学 TeX")
    inner = tex
    opening, closing = r"\begin{gathered}", r"\end{gathered}"
    if tex.startswith(opening) and tex.endswith(closing):
        inner = tex[len(opening):-len(closing)].strip()
        commands.add("\\")
    if not inner or any(match[1] not in commands for match in COMMAND.finditer(inner)) or inner.endswith("\\"):
        raise ValueError("公式只接受数学命令，编号由原文生成")
    plain = COMMAND.sub("", inner)
    if any(char in plain for char in ("%", "&", "$", "#")):
        raise ValueError("请填写公式表达式，外层数学环境由程序生成")
    depth = 0
    for char in plain:
        depth += int(char == "{") - int(char == "}")
        if not 0 <= depth <= 24: raise ValueError("公式 TeX 分组无效")
    if depth: raise ValueError("公式 TeX 分组未闭合")
    return tex


def reuse_fragment(item, text):
    """Reuse a legacy translation only when every protected literal maps uniquely."""
    if not isinstance(text, str) or not text.strip():
        return None
    literals = [(marker, "".join(part["text"] for part in parts)) for marker, parts in item.get("markers", {}).items()]
    if any(not literal for _, literal in literals): return None
    fragments, offset = [], 0
    for marker, literal in literals:
        pattern = ((r"(?<![A-Za-z0-9])" if literal[0].isascii() and literal[0].isalnum() else "") + re.escape(literal)
                   + (r"(?![A-Za-z0-9])" if literal[-1].isascii() and literal[-1].isalnum() else ""))
        matches = list(re.finditer(pattern, text[offset:]))
        if len(matches) != sum(value == literal for _, value in literals[len(fragments):]):
            return None
        start, end = matches[0].span()
        fragments.append(safe_text(text[offset:offset + start], render_math=False) + marker)
        offset += end
    fragments.append(safe_text(text[offset:], render_math=False))
    try:
        return validate_fragment(item, "".join(fragments))
    except ValueError:
        return None


def math_text(text, *, script=False):
    result = []
    for char in text:
        if char in MATH_CHARS:
            value = MATH_CHARS[char]
            if char in "′″" and not script:
                result.append("{}^{" + value + "}")
            else:
                result.append(value + (" " if value.startswith("\\") else ""))
        elif char.isascii() and char in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-=(),.[ ]/:;<>!|":
            result.append(char)
        elif ENCODING_ISSUE.fullmatch(char):
            result.append(r"\square ")
        elif not char.isspace():
            result.append(r"\text{" + safe_text(char) + "}")
    return "".join(result)


def part_tex(part):
    if fraction := part.get("fraction"):
        return r"\frac{" + math_text(fraction["numerator"]) + "}{" + math_text(fraction["denominator"]) + "}"
    notation = math_text(part["text"], script=bool(part.get("script")))
    if part.get("script") in {"sup", "sub"}:
        return ("^" if part["script"] == "sup" else "_") + "{" + notation + "}"
    return notation


def marker_tex(parts):
    if any(part.get("script") or part.get("fraction") or any(c in MATH_CHARS for c in part["text"]) for part in parts):
        value = "".join(part_tex(part) for part in parts)
        return r"\(" + ("{}" if value.startswith(("^", "_")) else "") + value + r"\)"
    return safe_text("".join(part["text"] for part in parts))


def restored(item, tex):
    pieces, end = [], 0
    for match in MARKER.finditer(tex):
        pieces.extend((render_literal_math(tex[end:match.start()]), marker_tex(item["markers"][match[0]])))
        end = match.end()
    pieces.append(render_literal_math(tex[end:]))
    return "".join(pieces)


def render_literal_math(tex):
    # These literals occur in saved/manual fragments outside protected math.
    # Use math fonts while leaving TeX commands and all other characters intact.
    return "".join(safe_text(char) if char in MATH_CHARS else char for char in tex)


def wrap_formula(expression, number):
    if number and FORMULA_NUMBER.fullmatch(number):
        return r"\begin{equation}" + expression + r"\tag{" + number[1:-1] + r"}\end{equation}"
    return r"\[" + expression + r"\]"


def formula_tex(item, override=None):
    expression = validate_math_override(override) if override else formula_expression(item)
    return wrap_formula(expression, item["formula"].get("number"))


def formula_expression(item):
    formula = item["formula"]
    spans = [span for span in formula.get("spans", []) if span["text"].strip()]
    number = formula.get("number")
    if number and spans and spans[-1]["text"].strip() == number:
        spans.pop()
    if not spans: return math_text(item["source"])
    size = max(span["size"] for span in spans)
    base_spans = [span for span in spans if span["size"] >= size * .9]
    baselines = []
    for span in sorted(base_spans, key=lambda span: span["origin"][1]):
        baseline = span["origin"][1]
        if not baselines or baseline - baselines[-1] > size * .78:
            baselines.append(baseline)
    groups = [[] for _ in baselines]
    for span in spans:
        baseline = span["origin"][1]
        index = min(range(len(baselines)), key=lambda i: abs(baseline - baselines[i]))
        groups[index].append(span)
    rows = []
    for group in groups:
        baseline = median(span["origin"][1] for span in group if span["size"] >= size * .9)
        script, pending, row = None, [], []
        used_scripts = set()

        def flush():
            if pending:
                if script:
                    if not row or script in used_scripts:
                        row.append("{}")
                        used_scripts.clear()
                    used_scripts.add(script)
                else:
                    used_scripts.clear()
                row.append((script + "{" if script else "") + "".join(pending) + ("}" if script else ""))
                pending.clear()

        for span in sorted(group, key=lambda span: span["origin"][0]):
            delta = span["origin"][1] - baseline
            role = ("_" if delta > size * .09 else "^" if delta < -size * .09 else None) if span["size"] < size * .9 else None
            if role != script:
                flush()
                script = role
            value = span["text"].strip()
            if re.fullmatch(r"log|exp|sin|cos|sup|max|min|lim", value):
                pending.append("\\" + value + " ")
            elif re.fullmatch(r"[A-Za-z]{2,}", value):
                pending.append(r"\mathit{" + value + "}")
            else:
                pending.append(math_text(value, script=bool(script)))
        flush()
        rows.append("".join(row))
    return rows[0] if len(rows) == 1 else r"\begin{gathered}" + r" \\ ".join(rows) + r"\end{gathered}"


def table_tex(item, cell_text=None):
    rows = item["table"]["rows"]
    if not rows: return ""
    count = max(map(len, rows))
    widths = [.9] if count == 1 else [.29, .65] if count == 2 else [.2] + [.70 / (count - 1)] * (count - 1)
    lines = [r"\begin{small}", r"\setlength{\tabcolsep}{2pt}", r"\begin{longtable}{@{}"
             + "".join(r">{\raggedright\arraybackslash}p{" + f"{w:.4f}" + r"\textwidth}" for w in widths) + "@{}}",
             r"\hline"]
    for index, row in enumerate(rows):
        cells = cell_text[index] if cell_text else [safe_text(cell) for cell in row]
        fields = [re.sub(r"(?<![0-9.])([+−-]?\d+\.\d+)(\*{1,3})(?!\*)",
                         lambda match: match[1] + r"\textsuperscript{" + match[2] + "}", cell)
                  for cell in cells]
        used = [position for position, field in enumerate(fields) if field]
        if count > 2 and len(used) == 1 and re.search(r"[A-Za-z]{3,}", row[used[0]]):
            alignment = "l" if used[0] == 0 else "c"
            lines.append(r"\multicolumn{" + str(count) + "}{" + alignment + "}{" + fields[used[0]] + r"} \\")
        else:
            lines.append(" & ".join(fields + [""] * (count - len(fields))) + r" \\")
    lines.extend((r"\hline", r"\end{longtable}", r"\end{small}"))
    return "\n".join(lines)


def review_tex(item, fragment=None, *, items=None, fragments=None):
    if item["kind"] == "formula": return formula_tex(item, fragment)
    translated = (restored(item, sanitize_fragment(item, deduplicate_markers(item, fragment), chinese=False))
                  if fragment else None)
    if item["kind"] == "table" and item.get("table"):
        cells = table_cells_tex(item, items, fragments or {}) if items is not None else None
        return (translated + "\n" if translated else "") + table_tex(item, cells)
    return translated


def original_tex(item):
    if item.get("literal_translation"): return safe_text(item["literal_translation"])
    if "masked_source" in item: return restored(item, safe_text(item["masked_source"]))
    return safe_text(item["source"])


MISSING_TEX = r"\textit{【待补译】}"


def translated_text(item, fragment):
    raw = deduplicate_markers(item, fragment)
    if item["translate"] and "\n" in raw:
        # Old bilingual fragments can place a verbatim source copy on its own
        # line or paragraph. Keep the translated blocks and recheck their markers.
        variants = (item["source"], item.get("masked_source", ""), safe_text(item["source"]))
        sources = {" ".join(value.split()) for value in variants if value.strip()}
        for separator in ("\n\n", "\n"):
            blocks = raw.split(separator)
            kept = [block for block in blocks if " ".join(block.split()) not in sources]
            if 0 < len(kept) < len(blocks) and any(block.strip() for block in kept):
                raw = separator.join(kept)
    return restored(item, sanitize_fragment(item, raw, chinese=item["translate"]))


def without_translation(item):
    if item.get("literal_translation") or not item["translate"]:
        return original_tex(item)
    return MISSING_TEX


def table_cells_tex(item, items, fragments, *, translation_only=False):
    def cell_tex(key):
        if not key or key not in items:
            return ""
        field = items[key]
        if raw := fragments.get(key):
            try:
                if translation_only: return translated_text(field, raw)
                return restored(field, sanitize_fragment(field, raw, chinese=False))
            except ValueError:
                pass
        return without_translation(field) if translation_only else original_tex(field)

    grid = item["table"].get("cell_ids")
    if grid is None and translation_only:
        # Older plans can contain raw table rows without individually translatable cells.
        return [[MISSING_TEX if re.search(r"[^\W\d_]{2,}", cell) else safe_text(cell)
                 for cell in row] for row in item["table"]["rows"]]
    return [[cell_tex(key) for key in row] for row in grid or []]


def references_tex(references):
    lines = []
    if references:
        lines.extend((r"\section*{参考文献}", r"\begin{enumerate}"))
    for ref in references:
        text = []
        for part in ref.get("parts") or [{"text": ref["raw_citation"]}]:
            label = safe_text(part["text"])
            if href := part.get("href"):
                label = url_tex(href, label, visible_url=part["text"].startswith(("https://", "http://")))
            text.append(label)
        for href in ref.get("source_links", []):
            text.append(r"\hspace{0.4em}" + url_tex(href, "原文链接"))
        numbers = [str(n) for n in ref.get("numbers",[]) if str(n).isdecimal()]
        anchors = "".join(r"\hypertarget{original-ref-" + n + "}{}" for n in numbers)
        label = r"\item[" + ",".join(numbers) + r".] " if numbers else r"\item "
        lines.append(label + anchors + r"\hypertarget{ref-" + str(ref["ordinal"]) + "}{}" + "".join(text))
    if references:
        lines.append(r"\end{enumerate}")
    return "\n".join(lines) + "\n"


def encoded_url(href):
    return quote(href, safe=":/?[]@!$&'()*+,;=%#-._~")


def url_tex(href, label, *, visible_url=False):
    encoded = encoded_url(href).replace("%", r"\%").replace("#", r"\#")
    if visible_url:
        label = r"\nolinkurl{" + encoded + "}"
    return r"\href{" + encoded + "}{" + label + "}"


def save_source_formula(source, index, bounds, destination):
    with pymupdf.open() as cropped, pymupdf.open() as output:
        cropped.insert_pdf(source, from_page=index, to_page=index, links=False, annots=False, widgets=False)
        page = cropped[0]
        page.set_rotation(0)
        clip = pymupdf.Rect(bounds) & page.rect
        if clip.is_empty: raise ValueError("empty crop")
        page.clip_to_rect(clip)
        page.set_cropbox(clip)
        target = output.new_page(width=clip.width, height=clip.height)
        target.show_pdf_page(target.rect, cropped, 0)
        output.save(destination, garbage=4, clean=True, deflate=True)


def saved_formula_splits(source, items):
    """Find source displays split across saved items without rewriting old revisions."""
    by_page = defaultdict(list)
    previous = None
    for item in items:
        if item["kind"] in {"formula", "body"}:
            by_page[item["page"]].append(item)
            if previous and previous["locations"] and item["locations"]:
                left, right = previous["locations"][-1], item["locations"][0]
                x, y = left.get("bbox"), right.get("bbox")
                if (x and y and left["page"] == right["page"] and left.get("block_no") == right.get("block_no")
                        and 1 < y[0] - x[0] and -.8 * (x[3] - x[1]) < y[0] - x[2] < 1
                        and abs(y[1] - x[1]) < 4 and re.search(r"[A-Za-zα-ωΑ-Ω]$", previous["source"])
                        and re.match(r"^[a-zα-ω]\s*\(", item["source"])):
                    yield previous
            previous = item
        else:
            previous = None
    for number, candidates in by_page.items():
        if not candidates or not any(item["kind"] == "formula" for item in candidates):
            continue
        page = source[number - 1]
        for _, bounds in display_fraction_regions(page, source_lines(page)):
            region = pymupdf.Rect(bounds)
            matches = [item for item in candidates if any(
                location["page"] == number and location.get("bbox")
                and region.contains(pymupdf.Rect(location["bbox"]).tl)
                and region.contains(pymupdf.Rect(location["bbox"]).br)
                for location in item["locations"])]
            if len(matches) > 1 and not any(item.get("source_formula_box") for item in matches):
                yield matches[0]


def compile_document(directory, output, *, limit=180):
    if not (executable := shutil.which("xelatex")):
        return None, "未找到 XeLaTeX，请安装后加入 PATH。"
    command = [executable, "-no-shell-escape", "-halt-on-error", "-file-line-error",
               "-interaction=nonstopmode", "-output-directory=" + str(output), "main.tex"]
    logs = []
    for _ in range(2):
        try:
            result = subprocess.run(command, cwd=directory, capture_output=True, timeout=limit,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            logs.append((result.stdout + result.stderr).decode("utf-8", errors="replace"))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, "\n".join(logs + [str(exc)])
        if result.returncode: return None, "\n".join(logs)
    pdf = output / "main.pdf"
    return (pdf if pdf.exists() else None), "\n".join(logs)


def preflight(work_dir=None):
    with TemporaryDirectory(prefix="workbench-xelatex-", dir=work_dir) as temp:
        directory = Path(temp)
        with pymupdf.open() as probe:
            page = probe.new_page(width=20, height=20)
            page.draw_rect((2, 2, 18, 18))
            page.get_pixmap().save(directory / "probe.png")
        (directory / "main.tex").write_text(
            PREAMBLE + r"""
\begin{document}
中文字体与模板预检。 \(\mathbb{R}\)
\begin{equation}\frac{x_1}{2}=\alpha^2\tag{1}\end{equation}
\begin{longtable}{>{\raggedright\arraybackslash}p{4cm}}表格与单位 \\ \end{longtable}
\includegraphics[width=1cm]{probe.png}
\href{https://example.invalid}{链接}
\end{document}
""", encoding="utf-8")
        pdf, log = compile_document(directory, directory, limit=60)
        if pdf:
            try:
                with pymupdf.open(pdf) as document:
                    if "中文字体与模板预检" in document[0].get_text(): return
            except (OSError, RuntimeError):
                pass
        raise TexCompileError(log[-9000:] or "XeLaTeX 预检未生成可搜索的中文 PDF。")


def render(directory, pdf_path, plan, fragments, confirmed=None):
    directory = Path(directory).resolve()
    (directory / "chapters").mkdir(parents=True, exist_ok=True)
    (directory / "assets").mkdir(exist_ok=True)
    confirmed = confirmed or set()
    issues, figures = [], []
    source_formulas = []

    def add_issue(item, code):
        key = (item["id"] if item else None, code)
        if key not in confirmed:
            issues.append({"item_id": key[0], "code": code, "page": item["page"] if item else None,
                           "message": ISSUE_MESSAGES.get(code, "请核对原文页。")})

    chapters = defaultdict(list)
    identifiers = set()
    translated_bodies = {}
    title = "全文翻译"
    by_id = {item["id"]: item for item in plan["items"]}
    with pymupdf.open(pdf_path) as source:
        repaired_boxes = {}
        for item in {item["id"]: item for item in saved_formula_splits(source, plan["items"])}.values():
            add_issue(item, "FORMULA_CONTINUITY")
        for item in plan["items"]:
            ident, kind = item["id"], item["kind"]
            if ident in identifiers:
                add_issue(item, "DUPLICATE_PARAGRAPH")
                continue
            identifiers.add(ident)
            for code in item["issues"]:
                add_issue(item, code)
            raw = fragments.get(ident)
            if raw and kind != "formula":
                try:
                    value = translated_text(item, raw)
                    if kind in {"body","abstract","paragraph"}:
                        plain = re.sub(r"\s+", "", MARKER.sub("", raw))
                        if len(plain)>48 and translated_bodies.setdefault(plain,item["source"])!=item["source"]:
                            add_issue(item,"REPEATED_BODY")
                        if any(en and zh and re.search(r"\b"+re.escape(en)+r"\b",item["source"],re.I)
                               and zh not in raw for en,zh in plan.get("glossary",())):
                            add_issue(item,"TERM_MISMATCH")
                    if re.search(r"\d", MARKER.sub("", raw)):
                        add_issue(item, "NEW_NUMBER")
                except ValueError:
                    add_issue(item, "INVALID_FRAGMENT")
                    value = without_translation(item)
            else:
                if item["translate"]:
                    add_issue(item, "MISSING_TRANSLATION")
                value = without_translation(item)
            if kind == "table_cell": continue
            if kind == "title":
                title = value
                continue
            if kind == "formula":
                if item.get("source_formula_box") and not raw:
                    try:
                        name = ident + ".pdf"
                        save_source_formula(source, item["page"] - 1, item["source_formula_box"],
                                            directory / "assets" / name)
                        source_formulas.append({"item_id": ident, "source_page": item["page"], "asset": name})
                        value = r"\[\includegraphics[width=.85\linewidth,keepaspectratio]{assets/" + name + r"}\]"
                    except (IndexError, OSError, RuntimeError, ValueError):
                        add_issue(item, "ASSET_MISSING")
                        value = formula_tex(item)
                else:
                    try:
                        value = formula_tex(item, raw)
                    except ValueError:
                        add_issue(item, "INVALID_FRAGMENT")
                        value = formula_tex(item)
            elif kind == "heading":
                tag = ("section", "subsection", "subsubsection")[min(item.get("level", 1), 3) - 1]
                value = "\\" + tag + "*{" + value + "}"
            elif kind == "abstract":
                value = r"\begin{abstract}" + value + r"\end{abstract}"
            elif kind == "figure":
                try:
                    asset = item.get("asset", {})
                    number = asset.get("page", item["page"])
                    page = source[number - 1]
                    if page.rotation:
                        page.set_rotation(0)
                    if number not in repaired_boxes:
                        repaired_boxes[number] = figure_boxes(page)
                    bounds = repaired_boxes[number].get(item.get("number")) or asset.get("bbox")
                    if not bounds: raise ValueError("missing crop")
                    clip = pymupdf.Rect(bounds) & page.rect
                    if clip.is_empty: raise ValueError("empty crop")
                    (page.get_pixmap(clip=clip, dpi=220, alpha=False)
                         .save(directory / "assets" / (ident + ".png")))
                    figures.append(item | {"bbox": list(clip)})
                    fraction = clip.width / page.rect.width
                    width = "1" if fraction >= .75 else ".95" if fraction >= .54 else ".78" if fraction >= .30 else ".55"
                    value = (r"\begin{center}\begin{minipage}{\linewidth}\centering"
                             + r"\hypertarget{tex-figure-" + ident + r"}{}"
                             + r"\includegraphics[width=" + width + r"\linewidth,height=.70\textheight,keepaspectratio]"
                             + "{assets/" + ident + ".png}"
                             + r"\par\nobreak\smallskip\hypertarget{tex-caption-" + ident + r"}{}"
                             + value + r"\end{minipage}\end{center}")
                except (IndexError, OSError, RuntimeError, ValueError):
                    add_issue(item, "ASSET_MISSING")
            elif kind == "table" and item.get("table"):
                value = (r"\Needspace{4\baselineskip}\par\noindent " + value + "\n"
                         + table_tex(item, table_cells_tex(item, by_id, fragments, translation_only=True)))
            elif kind == "footnote":
                value = r"\par{\footnotesize " + value + "}"
            chapters[item["chapter"]].extend((f"% {ident}", value, ""))
    for ident in fragments.keys() - identifiers:
        add_issue({"id": ident, "page": None}, "UNKNOWN_PARAGRAPH")
    for ordinal, ref in enumerate(plan["references"], 1):
        marker = {"id": "ref-" + str(ref["ordinal"]), "page": ref["locations"][0]["page"]}
        if ordinal != ref["ordinal"] or "".join(part["text"] for part in ref.get("parts", [])) != ref["raw_citation"]:
            add_issue(marker, "REFERENCE_SEQUENCE")
        for code in ref["issues"]:
            add_issue(marker, code)
    ordered = []
    references_input = None
    if plan["references"]:
        name = "chapters/references.tex"
        (directory / name).write_text(references_tex(plan["references"]), encoding="utf-8")
        references_input = r"\input{" + name + "}"
    for index, (chapter, parts) in enumerate(chapters.items()):
        if references_input and chapter == plan.get("references_before"):
            ordered.append(references_input)
            references_input = None
        name = f"chapters/{index:03}.tex"
        (directory / name).write_text("\n".join(parts) + "\n", encoding="utf-8")
        ordered.append(r"\input{" + name + "}")
    if references_input:
        ordered.append(references_input)
    (directory / "main.tex").write_text(
        PREAMBLE + r"\title{" + title + "}\n" + r"\author{" + "、".join(safe_text(a) for a in plan["authors"])
        + "}\n" + r"\date{}" + "\n" + r"\begin{document}" + "\n" + r"\maketitle" + "\n"
        + "\n".join(ordered) + "\n" + r"\end{document}" + "\n", encoding="utf-8")
    (directory / "README.md").write_text(
        "# 全文翻译 TeX\n\n使用安装了 CTeX、Fandol 中文字体及模板宏包的 XeLaTeX，在本目录运行 "
        "xelatex -no-shell-escape main.tex 两次。检测到宋体和黑体时优先使用这两个 TrueType 字体，其他环境使用 Fandol。"
        "原页坐标、段落和疑点见 source-map.json。成品的页码、图片和链接验证见 pdf-review.json。\n",
        encoding="utf-8")
    pdf, log = None, directory / "compile.log"
    quality = None
    with TemporaryDirectory(prefix="workbench-xelatex-", dir=directory.parent) as temporary:
        built, transcript = compile_document(directory, Path(temporary))
        log.write_text(transcript, encoding="utf-8")
        if built:
            pdf = directory / "translation.pdf"
            shutil.copyfile(built, pdf)
            expected_links = {encoded_url(part["href"]) for ref in plan["references"]
                              for part in ref.get("parts", []) if part.get("href")}
            expected_links.update(encoded_url(link) for ref in plan["references"]
                                  for link in ref.get("source_links", []))
            quality = tex_quality.verify(pdf, transcript, figures, expected_links,
                                         expect_chinese=any(HAN.search(raw) for raw in fragments.values()))
            issues.extend(quality["issues"])
        else:
            add_issue(None, "COMPILE_FAILED")
    (directory / "source-map.json").write_text(
        json.dumps({"source_sha256": plan["source_sha256"], "source_pages": plan.get("pages"),
                    "title": plan.get("title"), "authors": plan["authors"], "sections": plan.get("sections", []),
                    "items": plan["items"],
                    "translation_only": True, "reference_version": plan.get("reference_version"),
                    "references": plan["references"], "issues": issues,
                    "confirmations": [{"item_id": item, "code": code}
                                      for item, code in sorted(confirmed, key=lambda key: (key[0] or "", key[1]))]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    names = ["README.md", "main.tex", "source-map.json", "compile.log"]
    if quality is not None:
        quality["translation_only"] = True
        quality["preserved_source_formulas"] = source_formulas
        (directory / "pdf-review.json").write_text(
            json.dumps(quality, ensure_ascii=False, indent=2), encoding="utf-8")
        names.append("pdf-review.json")
    archive = directory / "source.zip"
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for name in [*(directory / name for name in names), *sorted((directory / "chapters").glob("*.tex")),
                     *sorted((directory / "assets").iterdir())]:
            bundle.write(name, name.relative_to(directory).as_posix())
    return {"pdf": pdf, "zip": archive, "log": log, "issues": issues}
