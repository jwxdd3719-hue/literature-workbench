"""Deterministic masking and rendering of protected notation in body translations."""

import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from statistics import median

from .errors import invalid_if
from .pdf.layout import TRANSLIGATURE

HAN = re.compile(r"[\u3400-\u9fff]")
NUMBER = r"[+\-−]?\d+(?:[.,]\d+)*(?:[eE][+\-−]?\d+)?"
NUMBER_LIST = r"\d+(?:[.,]\d+)?(?:\s*[,;–−\-]\s*\d+(?:[.,]\d+)?)*"
UNIT = r"%|°[CF]|[μµu]m|nm|mm|cm|km|mL|ml|mg|kg|Hz|[kMG]Hz|min|ms|µs|s|K|MB|GB|BLEU|dB"
INLINE = re.compile(
    r"\\\([^\n]+?\\\)|(?<!\$)\$[^\n$]+\$(?!\$)"
    r"|(?<!\w)[A-Za-zα-ωΑ-Ω]\s*\([^()\n]{1,42}\)"
    r"|(?<!\w)[A-Za-zα-ωΑ-Ω](?:[_^](?:\{[^{}\n]+\}|[\w−+-]+))+"
)
IDENTIFIERS = re.compile(
    r"https?\s*:\s*//[^\s<>，。；）]+|\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
    rf"|\[\s*{NUMBER_LIST}\s*\]|\(\s*{NUMBER_LIST}\s*\)"
    r"|(?<![\w-])(?:18|19|20)\d{2}[a-z]\b|[-–—−]+>|[←→↔]"
    r"|(?<![\w-])\d+[A-Z]{2,}\d*(?![\w-])"
    r"|(?<![\w-])(?:\d+[A-Z][a-z][A-Za-z0-9_-]*|[A-Za-z][A-Za-z0-9]*[a-z0-9][A-Z][A-Za-z0-9_-]*)(?![\w-])"
    rf"|(?<!\w){NUMBER}(?:\s?(?:{UNIT})(?![A-Za-z]))?"
    r"|(?<![\w-])[A-Z]{2,}[A-Z0-9]*(?![\w-])|[=<>≤≥≠≈∼±∑∏∫∈∉∂∞⟪⟫]"
    r"|[α-ωΑ-Ω∇⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉]"
)
MATH_FONT = re.compile(r"CM(?:MI|SY|EX)|MATH|SYMBOL", re.I)
PROSE_ROLES = (
    (r"(?:conditional\s+)?probability", r"(?:条件)?概率", "概率"),
    (r"source sentence", r"(?:源(?:语言)?句(?:子)?|原句)", "源句"),
    (r"target sentence", r"目标(?:语言)?句(?:子)?", "目标句"),
    (r"(?:each|target|source) (?:word|token)", r"(?:每个|目标|源)?(?:单词|词元|词)", "词"),
    (r"learning rate", r"学习率", "学习率"),
    (r"loss function", r"损失函数", "损失函数"),
)


def rich_text(text, script):
    parts = []
    for char, kind in zip(text, script):
        if parts and parts[-1]["script"] == kind:
            parts[-1]["text"] += char
        else:
            parts.append({"text": char, "script": kind})
    return parts


def mark_font_regions(text, spans):
    ranges, scripts = [], {}
    for location in spans:
        if location["kind"] != "inline_math": continue
        spans_on_line = location["spans"]
        if not spans_on_line: continue
        size = max(span["size"] for span in spans_on_line)
        normal = [span["origin"][1] for span in spans_on_line if span["size"] >= size * .88]
        baseline = median(normal)
        extracted = ""
        annotations = []
        for span in spans_on_line:
            small = span["size"] < size * .90
            delta = span["origin"][1] - baseline
            script = ("sub" if delta > size * .09 else "sup" if delta < -size * .09 else None) if small else None
            piece = span["text"].translate(TRANSLIGATURE)
            math_font = bool(MATH_FONT.search(span["font"]))
            extracted += piece
            annotations.extend((math_font, script) for _ in piece)
        # The reading text may have joined a broken PDF line or normalized a ligature.
        low, high = location["char_from"], min(location["char_to"], len(text))
        sources = SequenceMatcher(None, extracted, text[low:high], autojunk=False)
        for raw, stored, count in sources.get_matching_blocks():
            for step in range(count):
                is_math, script = annotations[raw + step]
                offset = low + stored + step
                if script and not text[offset].isspace():
                    scripts[offset] = script
                if (is_math or script) and not text[offset].isspace():
                    ranges.append((offset, offset + 1))
    return ranges, scripts


def group_ranges(text, ranges):
    grouped = []
    for start, end in sorted(ranges):
        if grouped:
            last_start, last_end = grouped[-1]
            bridge = text[last_end:start]
            if start <= last_end or (len(bridge) <= 7 and re.fullmatch(r"[ \t,=+−\-/|.]+", bridge)
                                     and not re.search(r"\.\s", bridge)):
                grouped[-1] = (last_start, max(last_end, end))
                continue
        grouped.append((start, end))
    return grouped


@dataclass
class MaskedBody:
    text: str
    markers: dict
    pattern: re.Pattern
    roles: dict

    def for_model(self, piece):
        # Put the literal notation beside its token, so the model sees which noun it qualifies.
        return self.pattern.sub(lambda hit: hit[0] + self.hint(hit[0]), piece)

    def hint(self, marker):
        return "⟪" + self.literal(marker) + "⟫"

    def literal(self, marker):
        return "".join(part["text"] for part in self.markers[marker])

    def unmask(self, piece):
        return self.pattern.sub(lambda hit: self.literal(hit[0]), piece)

    def restore_literals(self, source_piece, answer):
        markers = self.pattern.findall(source_piece)
        invalid_if(self.pattern.search(answer) or "⟪" in answer or "⟫" in answer, "Model mixed notation output modes")
        originals = [self.literal(marker) for marker in markers]
        if not markers: return self.restore(source_piece, answer)
        terms = []
        alphanumeric = r"[A-Za-z0-9_α-ωΑ-Ω]"
        for value in sorted(set(originals), key=lambda item: (-len(item), item)):
            term = re.escape(value)
            if re.match(alphanumeric, value):
                term = rf"(?<!{alphanumeric})" + term
            if re.match(alphanumeric, value[-1]):
                term += rf"(?!{alphanumeric})"
            terms.append(term)
        occurrences = list(re.finditer("|".join(terms), answer))
        # Exact literals in the original order provide an unambiguous mapping back to source glyphs.
        invalid_if([match[0] for match in occurrences] != originals, "Literal notation must match the source")
        for marker, match in reversed(list(zip(markers, occurrences))):
            answer = answer[:match.start()] + marker + answer[match.end():]
        parts, issues = self.restore(source_piece, answer)
        return parts, issues | {"MODEL_NOTATION_FORMAT"}

    def restore(self, source_piece, answer):
        expected = Counter(self.pattern.findall(source_piece))
        issues = set()
        # Some compatible models echo the hint. Remove it only when it matches the neighboring token.
        for marker in expected:
            token, exact_hint = re.escape(marker), re.escape(self.hint(marker))
            answer = re.sub(token + r"[ \t]*" + exact_hint, marker, answer)
            original = re.sub(r"\s+", "", self.literal(marker))
            answer = re.sub(token + r"\s*⟪([^⟪⟫]+)⟫",
                            lambda hit: marker if re.sub(r"\s+", "", hit[1]) == original else hit[0], answer)
            if (minutes := re.fullmatch(rf"({NUMBER})\s?min", self.literal(marker))):
                # The attached hint may be localized even though the marker itself is intact.
                local_hint = r"[ \t]*⟪[ \t]*" + re.escape(minutes[1]) + r"[ \t]*分钟[ \t]*⟫"
                answer, repaired = re.subn(token + local_hint, marker, answer)
                if repaired:
                    issues.add("MODEL_NOTATION_FORMAT")
            parts = re.fullmatch(r"(\[\[[A-Z]+)(\d+)(\]\])", marker)
            spaced_digits = r"[ \t,，、]*".join(parts[2])
            tagged = re.escape(parts[1]) + spaced_digits + re.escape(parts[3]) + r"[ \t]*" + exact_hint
            # Recover localized spacing/punctuation only when both the digits and literal hint agree.
            answer, repaired = re.subn(tagged, marker, answer)
            if repaired:
                issues.add("MODEL_NOTATION_FORMAT")
        if Counter(self.pattern.findall(answer)) != expected or "⟪" in answer or "⟫" in answer:
            raise ValueError("Protected notation changed")
        for occurrence in self.pattern.finditer(answer):
            if not (expected_role := self.roles.get(occurrence[0])):
                continue
            before = answer[max(0, occurrence.start() - 22):occurrence.start()]
            observed_role = next((role for _, zh, role in PROSE_ROLES
                                  if re.search(r"(?:" + zh + r")[\s，,（(：:]*$", before)), None)
            if observed_role and observed_role != expected_role:
                issues.add("MODEL_NOTATION_CONTEXT")
        plain = self.pattern.sub("", answer)
        invalid_if(not HAN.search(plain), "Missing translated text")
        parts = []
        for segment in self.pattern.split(answer):
            if segment in self.markers:
                parts.extend(self.markers[segment])
            elif segment:
                parts.append({"text": segment, "script": None})
        if re.search(r"\d", plain):
            issues.add("MODEL_NEW_NUMBER")
        return parts, issues


def mask(text, spans):
    font_ranges, scripts = mark_font_regions(text, spans)
    ranges = font_ranges + [match.span() for match in IDENTIFIERS.finditer(text)]
    ranges.extend((span["char_from"], span["char_to"]) for span in spans if span["kind"] == "protected_literal")
    fractions = {(span["char_from"], span["char_to"]): span["fraction"] for span in spans
                 if span["kind"] == "inline_fraction"}
    ranges.extend(fractions)
    for hit in INLINE.finditer(text):
        fragment = hit.group()
        if re.match(r"^[A-Za-z]\s*\(", fragment) and not (
            re.search(r"[|,=+\-<>α-ω\d]", fragment) or any(hit.start() <= start < hit.end() for start, _ in font_ranges)
        ):
            continue
        ranges.append(hit.span())
    prefix = "LW"
    while "[[" + prefix in text:
        prefix += "X"
    pattern = re.compile(r"(\[\[" + prefix + r"\d{4,}\]\])")
    markers, masked, roles = {}, [], {}
    previous = 0
    grouped = []
    for start, end in group_ranges(text, ranges):
        for low, high in sorted(fractions):
            if start <= low < end:
                if start < low:
                    grouped.append((start, low))
                grouped.append((low, high))
                start = high
        if start < end:
            grouped.append((start, end))
    for i, (start, end) in enumerate(grouped, 1):
        marker = f"[[{prefix}{i:04d}]]"
        fraction = fractions.get((start, end))
        markers[marker] = ([{"text": text[start:end], "script": None, "fraction": fraction}] if fraction else
                           rich_text(text[start:end], [scripts.get(p) for p in range(start, end)]))
        before = text[max(0, start - 40):start]
        role = next((role for en, _, role in PROSE_ROLES
                     if re.search(r"\b(?:" + en + r")[\s,(:]*$", before, re.I)), None)
        if role:
            roles[marker] = role
        masked.extend((text[previous:start], marker))
        previous = end
    masked.append(text[previous:])
    return MaskedBody("".join(masked), markers, pattern, roles)


def chunks(masked, limit=2000):
    prefix = 0
    text = masked.text
    while len(text) - prefix > limit:
        boundary = prefix + limit
        within = next((hit for hit in masked.pattern.finditer(text, prefix)
                       if hit.start() < boundary < hit.end()), None)
        if within:
            boundary = within.start()
        region = text[prefix:boundary]
        stops = list(re.finditer(r"[.!?]\s+|\n+", region))
        right = stops[-1].end() if stops else 0
        if right < len(region) // 2:
            right = region.rfind(" ") + 1
        if right < len(region) // 2:
            right = len(region)
        if (piece := text[prefix:prefix + right].strip()):
            yield piece
        prefix += right
    if piece := text[prefix:].strip():
        yield piece


def split_for_notation_retry(piece):
    # Split only at sentence or clause breaks to keep predicates and quantities together.
    midpoint = len(piece) // 2
    boundaries = [hit.end() for hit in re.finditer(r"[.!?;:]\s+|,\s+(?=(?:and|but|where|while|as)\b)", piece)
                  if len(piece) // 5 <= hit.end() <= len(piece) * 4 // 5]
    if boundaries:
        boundary = min(boundaries, key=lambda offset: abs(offset - midpoint))
        return [piece[:boundary].strip(), piece[boundary:].strip()]
    return []
