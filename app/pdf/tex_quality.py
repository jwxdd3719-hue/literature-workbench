"""Checks on the PDF emitted by XeLaTeX."""

import hashlib
import re

import pymupdf

from ..body_text import HAN

PAGE_MARGIN_MM = 25
OVERFULL = re.compile(r"Overfull \\[hv]box \(([\d.]+)pt too (?:wide|high)\)")

BLOCKING_PDF_ISSUES = {
    "PDF_CHECK_FAILED", "PDF_TEXT_OVERFLOW", "PDF_CHINESE_NOT_SEARCHABLE",
    "PDF_FIGURE_SEPARATED", "PDF_REFERENCE_LINKS_MISSING", "TYPESET_GLYPH_LOSS",
}


def verify(pdf, transcript, figures, expected_links, *, expect_chinese):
    report = {"pdf_sha256": None, "pages": [], "figures": [], "issues": [],
              "overfull_points": sorted({float(match) for match in OVERFULL.findall(transcript)}),
              "missing_reference_links": []}
    issues = report["issues"]

    def add(code, message, item=None):
        issues.append({"item_id": item["id"] if item else None, "page": item["page"] if item else None,
                       "code": code, "message": message})

    try:
        with pdf.open("rb") as stream:
            report["pdf_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        with pymupdf.open(pdf) as document:
            if not len(document): raise ValueError("empty PDF")
            incoming = document.resolve_names()
            links, overflow = set(), []
            margin = PAGE_MARGIN_MM * 72 / 25.4
            for page in document:
                page.get_pixmap(matrix=pymupdf.Matrix(.65, .65), alpha=False)
                words = page.get_text("words", clip=pymupdf.INFINITE_RECT())
                # A little protrusion (e.g. italics and punctuation) is normal.
                excess = max((max(margin - x0, x1 - (page.rect.width - margin))
                              for x0, _, x1, *_ in words), default=0)
                if excess > 9:
                    overflow.append(page.number + 1)
                report["pages"].append({"page": page.number + 1, "rendered": True,
                                        "searchable_chinese": any(HAN.search(word[4]) for word in words),
                                        "text_margin_overflow_pt": round(max(0, excess), 2)})
                links.update(link["uri"] for link in page.get_links() if link.get("uri"))
            if overflow:
                pages = "、".join(map(str, overflow))
                add("PDF_TEXT_OVERFLOW", f"译稿第 {pages} 页有文字越过正文边界，请核对长公式、表格或链接。")
            if expect_chinese and not any(page["searchable_chinese"] for page in report["pages"]):
                add("PDF_CHINESE_NOT_SEARCHABLE", "TeX 已有中文译文，但 PDF 文字层未提取出可搜索的中文。")
            for item in figures:
                ident = item["id"]
                image = incoming.get("tex-figure-" + ident, {}).get("page", -1)
                caption = incoming.get("tex-caption-" + ident, {}).get("page", -1)
                report["figures"].append({"item_id": ident, "number": item.get("number"),
                                          "source_page": item["page"], "source_bbox": item["bbox"],
                                          "pdf_page": image + 1 if image >= 0 else None,
                                          "caption_pdf_page": caption + 1 if caption >= 0 else None})
                if image != caption or image < 0 or not document[image].get_image_info():
                    add("PDF_FIGURE_SEPARATED", "PDF 中无法确认图片和图题同页，请检查成品。", item)
            missing = sorted(expected_links - links)
            report["missing_reference_links"] = missing
            if missing:
                add("PDF_REFERENCE_LINKS_MISSING", f"成品 PDF 缺少 {len(missing)} 个参考文献链接目标，请核对。")
    except (OSError, RuntimeError, ValueError):
        add("PDF_CHECK_FAILED", "成品 PDF 无法完整打开或渲染，请查看编译日志。")
    if "Missing character:" in transcript:
        add("TYPESET_GLYPH_LOSS", "排版字体缺少字形，请查看编译日志并核对 PDF。")
    return report
