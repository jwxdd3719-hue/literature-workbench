import json
import sys
from pathlib import Path

import pymupdf

from .document import PdfError, parse


def main():
    operation, input_path, output_path, *options = sys.argv[1:]
    output = Path(output_path)
    if operation in ("parse", "tex-plan"):
        process = parse
        if operation == "tex-plan":
            from .tex_source import plan as process
        try:
            result = {"data": process(Path(input_path))}
        except PdfError as error:
            result = {"error": str(error)}
    elif operation == "references":
        from .document import parse_references
        result = parse_references(Path(input_path))
    elif operation in ("inspect", "text", "search", "render", "geometry"):
        with pymupdf.open(input_path) as doc:
            if operation == "inspect":
                if not doc.is_pdf or doc.needs_pass or not doc.page_count:
                    raise ValueError
                doc[0].get_pixmap(matrix=pymupdf.Matrix(.1, .1))
                result = doc.page_count
            elif operation == "search":
                result = [dict(page=p.number+1, boxes=list(map(list, hits)), matrix=list(p.rotation_matrix),
                               width=p.rect.width, height=p.rect.height) for p in doc if (hits := p.search_for(options[0]))]
            else:
                page = doc[int(options[0]) - 1]
                w, h, matrix = page.rect.width, page.rect.height, page.rotation_matrix
                if operation == "render":
                    clip = None
                    if len(options) == 5:
                        clip = (pymupdf.Rect(list(map(float, options[1:]))) + (-3, -3, 3, 3)) * matrix
                    page.get_pixmap(dpi=150, clip=clip).save(output)
                    return
                if operation == "geometry":
                    result = dict(width=w, height=h, matrix=list(matrix))
                else:
                    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
                    spans = (s for b in page.get_text("dict", flags=flags)["blocks"]
                             for line in b.get("lines", []) for s in line["spans"])
                    result = []
                    for span in spans:
                        rect = pymupdf.Rect(span["bbox"]) * matrix
                        result.append([span["text"], rect.x0/w, rect.y0/h, rect.width/w, rect.height/h])
    else:
        return
    output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
