"""Compile controlled fragments in a fresh directory. Only locally named assets."""
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED
from uuid import uuid4

from ..visual_input import PDF_LOCK, fitz, raster, COMMANDS, digest

HEADER=r"""\documentclass[UTF8,11pt,a4paper,fontset=fandol]{ctexart}
\usepackage[left=26mm,right=26mm,top=25mm,bottom=26mm]{geometry}
\usepackage{amsmath,amssymb,graphicx,longtable,booktabs}
\usepackage[hidelinks]{hyperref}
\linespread{1.22}
\setlength{\parskip}{.25em plus .08em}
\setlength{\emergencystretch}{2em}
\allowdisplaybreaks
\clubpenalty=8000
\widowpenalty=8000
\newsavebox{\wbtable}
\newcommand{\wbmath}[1]{\sbox{\wbtable}{$\displaystyle #1$}\ifdim\wd\wbtable>.88\linewidth\resizebox{.88\linewidth}{!}{\usebox{\wbtable}}\else\usebox{\wbtable}\fi}
\newcommand{\wbfit}[1]{\par\noindent\sbox{\wbtable}{#1}\ifdim\wd\wbtable>\linewidth\resizebox{\linewidth}{!}{\usebox{\wbtable}}\else\usebox{\wbtable}\fi\par}
\begin{document}
"""
ENV=r"(?:equation\*?|align\*?|aligned|gather\*?|gathered|cases|matrix|pmatrix|bmatrix|split|array|tabular|longtable)"
LEX=re.compile(r"\\(?:(?:begin|end)\{"+ENV+r"\}|(?:label|ref|eqref)\{[a-zA-Z0-9:-]{1,60}\}|[a-zA-Z]+|[\\%#$&_{} !,;:\[\]()])")
ALLOWED=(set(COMMANDS) | {"ell", "Leftarrow", "Rightarrow", "Leftrightarrow",
                          "backslash", "setminus", "liminf", "limsup",
                          "mathop", "mathrel", "circ", "prime", "Pr",
                          "underset", "overset", "middle", "square", "natural", "top",
                          "perp", "substack", "ll", "gg", "bigl", "bigr", "Bigl", "Bigr",
                          "biggl", "biggr", "cmidrule", "triangleq", "searrow",
                          "nearrow", "subsetneq", "supsetneq", "varnothing",
                          "footnotesize", "pitchfork", "blacksquare", "ast", "rightrightarrows",
                          "mathfrak", "bullet", "triangle", "Longrightarrow", "Longleftarrow",
                          "Longleftrightarrow", "ni", "not", "hfill", "vee", "wedge",
                          "downarrow", "uparrow", "dagger", "ddagger", "displaystyle",
                          "textbackslash", "succ", "succeq", "prec", "preceq",
                          "xrightarrow", "xleftarrow", "leftrightarrow", "oplus",
                          "colon", "otimes"})-{"label","ref","eqref"}

def safe(tex):
    if not isinstance(tex,str) or re.search(r"\\label\{[az][0-9]+\}",tex) or len(tex)>250000 or "^^" in tex or re.search(r"[\x00-\x08\x0b-\x1f\x7f\ufffd]",tex):
        raise ValueError("TeX 字符不安全")
    i=0
    while i<len(tex):
        if tex[i]=="\\":
            m=LEX.match(tex,i)
            if not m or (m[0][1:].isalpha() and m[0][1:] not in ALLOWED):
                raise ValueError("仅支持受限 TeX 命令")
            i=m.end()
        elif tex[i] in "%#": raise ValueError("请转义特殊符号")
        else: i+=1
    return tex

def normalize_page(obj):
    """Repair unambiguous formatting differences before enforcing the TeX allowlist."""
    for block in obj["blocks"]:
        rev = block.get("rev")
        if block.get("join") in ("continue", "replace") and isinstance(rev, str) and re.fullmatch("[0-9]{1,9}", rev):
            block["rev"] = int(rev)
        if block.get("join") == "continue" and (type(block.get("rev")) != int or not block.get("prev")):
            block["join"] = "new_paragraph"
        text = re.sub(r"\\ne\b", r"\\neq", block["tex"])
        text = text.replace(r"\boldsymbol{\p}", r"\boldsymbol{p}")
        text = text.replace(r"\mathscr{", r"\mathcal{").replace(r"\|", r"\Vert ")
        if r"\begin{table}" in text and r"\end{table}" in text:
            text = re.sub(r"\\begin\{table\}(?:\[[htbp!]+\])?|\\end\{table\}|\\centering\b", "", text)
            text = text.replace(r"\caption{", r"\textbf{").replace(r"\begin{tabular}", "\n\n" + r"\begin{tabular}")
        text = re.sub(r"\\(toprule|midrule|bottomrule)(?=[A-Z])", r"\\\1 ", text)
        text = re.sub(r"\\(?:begin|end)\{itemize\}", "", text)
        text = re.sub(r"\\item\b", "●", text)
        text = re.sub(r"(?<=\d)%", r"\\%", text)
        if block.get("role") in ("body", "reference", "publication", "title", "section", "abstract") and r"\begin" not in text:
            text = re.sub(r"(?<!\\)&", r"\\&", text)
        block["tex"] = text
        if block.get("role") == "formula" and r"\tag{" in text and not re.search(r"\$|\\(?:begin|\[|\()", text):
            block["tex"] = text = r"\[" + text + r"\]"
        crop = block.get("crop")
        if (isinstance(crop, list) and len(crop) == 4 and all(type(v) is int and 0 <= v <= 1000 for v in crop)
                and max(crop) >= 100):
            block["crop"] = [v / 1000 for v in crop]
        if block.get("crop") and block.get("role") in ("figure", "table"):
            text = re.sub(r"\\(?:begin|end)\{figure\}|\\centering\b", "", text)
            text = re.sub(r"\\caption\{([^{}]+)\}", r"\1", text)
            text = re.sub(r"\\begin\{minipage\}\{[\d.]+\\textwidth\}|\\end\{minipage\}|\\(?:hfill|newline)\b", "\n", text)
            text = re.sub(r"^\s*\[[htbp!]+\]", "", text)
            text = text.replace("[原图见 crop；", "[").replace("原图见 crop", "").replace("见原图 crop", "见原图").replace("见原图crop", "见原图")
            # Images are always rasterized locally. Never open paths supplied by the model.
            text = re.sub(r"\\includegraphics(?:\[[^\]\n]*\])?\{[a-zA-Z0-9_.-]+\}", "", text).strip()
            block["tex"] = text
        if block.get("role") == "table" and r"\begin{longtable}" in text:
            # Printed numbers belong to the paper. Do not add a second automatic table number.
            text = re.sub(r"\\caption\{([^{}]{1,250})\}\s*\\\\", r"\\multicolumn{1}{l}{\1}\\\\", text)
            block["tex"] = text


def validate(obj,n):
    if type(obj.get("page"))!=int or obj["page"]!=n or type(obj.get("blocks"))!=list:
        raise ValueError("页码或块格式错误")
    if not obj["blocks"] and obj.get("blank") is not True: raise ValueError("空响应")
    normalize_page(obj)
    ids=set()
    for b in obj["blocks"]:
        key=b["id"]
        if key in ids or not re.fullmatch(f"P{n:03d}-B[0-9]{{1,6}}",key): raise ValueError("块编号错误")
        ids.add(key)
        if b["join"] not in ("standalone","new_paragraph","continue","replace") or not isinstance(b["source"],str):
            raise ValueError("缺少衔接或来源")
        if not isinstance(b.get("role"),str): raise ValueError("块类型错误")
        if b.get("join") in ("continue","replace") and (not isinstance(b.get("prev"),str) or type(b.get("rev"))!=int):
            raise ValueError("衔接引用错误")
        safe(b["tex"])
        if b.get("crop") is not None:
            l,t,x,y=b["crop"]
            if not 0<=l<x<=1 or not 0<=t<y<=1: raise ValueError("裁切范围")
    if not isinstance(obj.get("carry",{}),dict) or any(not isinstance(obj.get(k,[]),list) for k in ("terms","uncertain")):
        raise ValueError("衔接格式")
    return obj

def artifact(root,pid,version):
    if not re.fullmatch("[a-f0-9]{32}",version) or pid<=0: raise ValueError("版本无效")
    path=root/"tex-artifacts"/str(pid)/version
    if not path.resolve().is_relative_to(root.resolve()): raise ValueError("版本路径无效")
    return path

def combine(rows):
    segments=[]
    warnings=[]
    for row in rows:
        n=row["page"]
        if row["state"]!="已完成":
            segments.append(dict(id=f"P{n:03d}-missing",tex=f"〔原页 {n} 未完成翻译，保留原页待处理〕",crop=[0,0,1,1],page=n,rev=0,locked=True))
            continue
        page_blocks=row["data"]["blocks"]
        # Captions may precede the actual continuation at the top of a page.
        for i,item in enumerate(page_blocks):
            if item.get("join")=="continue" and i and not row.get("locked") and all(
                x["role"] in ("table","figure") and x["join"]=="standalone" for x in page_blocks[:i]
            ):
                page_blocks=[item,*page_blocks[:i],*page_blocks[i+1:]]
                break
        for j,b in enumerate(page_blocks):
            b=dict(b,page=n,rev=row["rev"],locked=row.get("locked",False))
            if b["join"] in ("continue","replace"):
                last=segments[-1] if segments else None
                if (j and last and last["page"] == n and last["id"] == b.get("prev")
                        and b["join"] == "continue" and not last.get("crop")):
                    segments.append(b)
                    continue
                if (j or not last or last["page"]!=n-1 or last["id"]!=b.get("prev")
                    or last["rev"]!=page_blocks[j].get("rev")
                    or b["join"]=="replace" and (last["locked"] or last.get("crop"))):
                    warnings.append(b["id"]+(" 替换未应用" if b["join"]=="replace" else "")+" 接续目标缺失、已变更或受保护，请核对")
                    if b["join"]=="replace":
                        segments.append(dict(id=b["id"],page=n,rev=b["rev"],locked=True,tex="〔跨页替换待人工确认〕"))
                        continue
                    b["join"]="new_paragraph"
                elif b["join"]=="replace":
                    b["sources"]=[last["id"]]
                    segments.pop()
            segments.append(b)
    # Keep a floating chart from splitting a sentence across columns. Retain
    # each block ID and revision so review edits still address the same text.
    for j in range(1,len(segments)-1):
        a,fig,b=segments[j-1:j+2]
        if (fig.get("crop") and fig.get("source","").startswith(("Figure ","Fig. "))
                and a["page"]==fig["page"]==b["page"] and not fig["locked"]
                and a.get("role")==b.get("role")=="body" and not a.get("crop")
                and not b.get("crop") and re.search(r"[a-z]$",a.get("source","").strip())
                and re.match(r"[a-z]",b.get("source",""))):
            segments[j],segments[j+1]=dict(b,inline=True),fig
    return segments,warnings

def consolidate_panels(page, items):
    """Use each embedded composite figure once if it spans several empty panel boxes."""
    if any(b["locked"] or b["tex"].strip() or not b.get("crop") for b in items):
        return
    w, h = page.rect.width, page.rect.height
    images = [fitz.Rect(i["bbox"]) & page.rect for i in page.get_image_info()]
    matched = {}
    for b in items:
        x, y, r, bottom = b["crop"]
        panel = fitz.Rect(x*w, y*h, r*w, bottom*h)
        found = [i for i, rect in enumerate(images) if (panel & rect).get_area() >= .7 * panel.get_area()
                 and rect.get_area() < .75 * page.rect.get_area()]
        if len(found) != 1:
            continue
        i = found[0]
        if i in matched:
            b["crop"] = None
            b["inline"] = True
        else:
            matched[i] = b
            rect = images[i]
            b["crop"] = [rect.x0/w, rect.y0/h, rect.x1/w, rect.y1/h]


def fill_single_image(page):
    images = [fitz.Rect(i["bbox"]) & page.rect for i in page.get_image_info()]
    large = [r for r in images if .035 < r.get_area() / page.rect.get_area() < .75]
    if len(large) == 1:
        r = large[0]
        return [r.x0/page.rect.width, r.y0/page.rect.height, r.x1/page.rect.width, r.y1/page.rect.height]


def figure_bounds(page, crop):
    """Snap a single approximate figure box to its embedded image without cutting off axes."""
    w, h = page.rect.width, page.rect.height
    target = fitz.Rect(crop[0]*w, crop[1]*h, crop[2]*w, crop[3]*h)
    candidates = []
    for image in page.get_image_info():
        rect = fitz.Rect(image["bbox"]) & page.rect
        overlap = (rect & target).get_area()
        if overlap and overlap / (target.get_area() + rect.get_area() - overlap) > .5:
            candidates.append(rect)
    if len(candidates) != 1:
        return crop
    rect = candidates[0]
    return [rect.x0/w, rect.y0/h, rect.x1/w, rect.y1/h]


def table_regions(page):
    """Find ruled tables below a caption, or framed tables immediately above it."""
    w,h=page.rect.width,page.rect.height
    clusters=page.cluster_drawings()
    result={}
    rules = sorted((d["rect"] for d in page.get_drawings()
                    if d["rect"].height < 2 and d["rect"].width > w*.2), key=lambda r:r.y0)
    for x,y,right,end,text,*_ in page.get_text("blocks"):
        if not (label := re.match(r"Table\s+(\d+)(?:[ \t]*[:.]|\s*\n)",text,re.I)):continue
        # Journal tables often have full-width top and bottom rules but no vertical sides.
        top = next((r for r in rules if -1 <= r.y0-end <= 8 and abs(r.x0-x)<6), None)
        if top is not None:
            bottom = next((r for r in rules if 20 < r.y0-top.y0 < h*.6
                           and abs(r.x0-top.x0)<3 and abs(r.x1-top.x1)<3), None)
            if bottom is not None:
                result[label[1]] = [max(0,(top.x0-1)/w),max(0,(top.y0-1)/h),
                                    min(1,(top.x1+1)/w),min(1,(bottom.y1+1)/h)]
                continue
        bounds=fitz.Rect()
        for rect in sorted(clusters,key=lambda r:r.y1,reverse=True):
            bottom=bounds.y0 if bounds else y
            if not 0<=bottom-rect.y1<=26 or rect.height<10:continue
            if min(right,rect.x1)-max(x,rect.x0)<.65*(right-x):continue
            bounds |= rect
        if bounds:
            result[label[1]]=[max(0,(bounds.x0-2)/w),max(0,(bounds.y0-2)/h),
                              min(1,(bounds.x1+2)/w),min(1,(bounds.y1+2)/h)]
    return result


def fit_longtable(match):
    spec, body = match.groups()
    # Plain l/c/r columns cannot wrap paragraphs. Infer the width from ordinary
    # rows as a model can declare three columns and then supply four cells.
    rows = [row for row in body.split(r"\\") if r"\multicolumn" not in row]
    counts = [1 + len(re.findall(r"(?<!\\)&", row)) for row in rows]
    count = max([len(spec), *counts])
    if not 2 <= count <= 12:
        return match[0]
    body = re.sub(r"\\multicolumn\{1\}\{l\}\{(表[^{}]+)\}", lambda m:
                  r"\multicolumn{" + str(count) + r"}{l}{" + m[1] + "}", body)
    width = r"p{\dimexpr\linewidth/" + str(count) + r"-2\tabcolsep-1pt\relax}"
    return r"\begin{longtable}{" + width * count + "}" + body + r"\end{longtable}"


def typeset_fragment(text):
    """Apply trusted layout commands after validation, never to editable source."""
    if text.strip().startswith(r"\begin{aligned}") and text.strip().endswith(r"\end{aligned}"):
        text = r"\[" + text + r"\]"
    # A prime already occupies TeX's superscript slot. Give a following
    # exponent its own empty base, including after an intervening subscript.
    text = re.sub(r"(?<=[A-Za-z}])('+)(?=(?:_(?:\{[^{}]+\}|[A-Za-z0-9]))?\^)",
                  r"\1{}", text)
    equation = re.fullmatch(r"(\\begin\{equation\}|\\\[)(.+?)(\\tag\{[^{}]+\})(\\end\{equation\}|\\\])", text.strip(), re.S)
    if equation and text.count(r"\tag{") == 1 and r"\]" not in equation[2] and r"\begin" not in equation[2] and r"\\" not in equation[2]:
        text = equation[1] + r"\wbmath{" + equation[2] + "}" + equation[3] + equation[4]
    text=text.replace("●",r"\textbullet{}")
    text = re.sub(r"\\begin\{longtable\}\{([lcr]+)\}(.*?)\\end\{longtable\}", fit_longtable, text, flags=re.S)
    start=r"\begin{tabular}"
    end=r"\end{tabular}"
    if text.count(start)==text.count(end)==1 and text.index(start)<text.index(end):
        a,b=text.index(start),text.index(end)+len(end)
        text=text[:a]+r"\wbfit{"+text[a:b]+"}"+text[b:]
    return text


class CompileFailure(ValueError):
    """Capture the failed input before the temporary directory disappears."""
    def __init__(self, path, index):
        self.tex = (path / "main.tex").read_text(encoding="utf8")
        log = path / "main.log"
        lines = log.read_text(encoding="utf8", errors="replace").splitlines() if log.exists() else []
        first = next((i for i, line in enumerate(lines) if line.startswith("!")), None)
        self.diagnostic = ""
        self.near = []
        self.anchors = {"a" + e["anchor"]: e["id"] for e in reversed(index) if not e["locked"]}
        if first is not None:
            self.diagnostic = "\n".join(lines[first:first+9])[:1500].replace(str(path), "<temp>")
            match = re.search(r"^l\.(\d+)", self.diagnostic, re.M)
            if match:
                before = "\n".join(self.tex.splitlines()[:int(match[1])])
                anchors = re.findall(r"\\label\{a(\d+)\}", before)
                if anchors:
                    self.near = [e["id"] for e in index if e["anchor"] == anchors[-1]]
        super().__init__("编译失败，已保留译文。" + (lines[first][:150] if first is not None else "请检查 XeLaTeX 环境。"))


def compile_pdf(root,pid,data,rows,changes=()):
    blocks,warnings=combine(rows)
    patch={c["id"]:c for c in changes}
    for edit in changes:
        if not edit.get("flow_after"):continue
        ids=[b["id"] for b in blocks]
        left=ids.index(edit["flow_after"])
        right=ids.index(edit["id"])
        if left>=right or any(b["locked"] for b in blocks[left:right+1]):
            raise ValueError("不可移动锁定或倒序段落")
        block=blocks.pop(right)
        blocks.insert(left+1,dict(block,inline=True))
    index=[]
    version=uuid4().hex
    dest=artifact(root,pid,version)
    parts=[HEADER]
    assets=[]
    with TemporaryDirectory(prefix="rc11-") as temp:
        path=Path(temp)
        with PDF_LOCK,fitz.open(stream=data,filetype="pdf") as doc:
            regions={}
            figures = {}
            for block in blocks:
                if block.get("role") == "figure":
                    figures.setdefault(block["page"], []).append(block)
            for number, items in figures.items():
                if len(items) > 1:
                    consolidate_panels(doc[number-1], items)
                if len(items) == 1 and not items[0]["locked"]:
                    bounds = fill_single_image(doc[number-1])
                    if bounds:
                        items[0]["crop"] = bounds
            for b in blocks:
                key=b["id"]
                if b.get("role")=="table" and not b.get("crop") and not b["locked"]:
                    if (label := re.match(r"Table\s+(\d+)\b",b.get("source",""),re.I)):
                        n=b["page"]
                        if n not in regions:regions[n]=table_regions(doc[n-1])
                        b["crop"]=regions[n].get(label[1])
                        if not b["crop"] and len(b["tex"])<120:
                            warnings.append(key+" 仅检测到表题，请核对原表")
                c=patch.get(key,{})
                if c and (c["rev"]!=b["rev"] or b["locked"]): raise ValueError("修订已变化或被锁定")
                if c.get("op")=="delete": continue
                text=typeset_fragment(safe(c["tex"] if c.get("op")=="replace" else b["tex"]))
                if c.get("op")=="before": parts.append("\n\n"+safe(c["tex"])+"\n\n")
                if b.get("join")!="continue" and not b.get("inline"): parts.append("\n\n")
                role=b.get("role")
                if role in ("title","section","subsection"):
                    text=("\\"+("section" if role=="title" else role)+"*{"+text+"}")
                elif role=="publication": text=r"{\small "+text+"}"
                if role == "table" and not b["locked"] and r"\begin{longtable}" in text and r"\end{longtable}" in text and text.count("&") >= 4:
                    b["crop"] = None
                if b.get("crop"):
                    if role == "figure" and not b["locked"]:
                        b["crop"] = figure_bounds(doc[b["page"]-1], b["crop"])
                    name=key+".png"
                    raster(doc[b["page"]-1],180 if key.endswith("-missing") else 240,b["crop"]).save(path/name)
                    assets.append(name)
                    text=r"\begin{center}\includegraphics[width=.93\linewidth,height=.70\textheight,keepaspectratio]{"+name+r"}\par "+text+r"\end{center}"
                # Avoid injecting labels inside open math/tabular syntax at a page seam.
                if b.get("join")=="continue" and index:
                    parts[-1]=parts[-1].removesuffix(r"\label{z"+index[-1]["anchor"]+"}")
                    anchor=index[-1]["anchor"]
                    parts.append(" "+text+r"\label{z"+anchor+"}")
                else:
                    anchor=str(len(index))
                    parts.append(r"\label{a"+anchor+"}"+text+r"\label{z"+anchor+"}")
                index.append({k:b[k] for k in ("id","page","rev","locked","sources") if k in b}|dict(anchor=anchor,order=len(index)+1))
                if c.get("op")=="after": parts.append("\n\n"+safe(c["tex"])+"\n\n")
        parts.append("\n\\null\\end{document}\n")
        (path/"main.tex").write_text("".join(parts),encoding="utf8")
        if not (exe := shutil.which("xelatex")): raise ValueError("请安装 XeLaTeX 后仅重编译")
        for _ in range(2):
            result=subprocess.run([exe,"-no-shell-escape","-halt-on-error","-interaction=nonstopmode","main.tex"],
                cwd=path,env=dict(os.environ,openin_any="p",openout_any="p",TEXMFOUTPUT=temp),
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,
                timeout=100,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            if result.returncode: raise CompileFailure(path, index)
        aux=(path/"main.aux").read_text("utf8",errors="replace")
        labels=dict(re.findall(r"\\newlabel\{([az]\d+)\}\{\{.*?\}\{(\d+)\}",aux))
        for entry in index:
            a=entry.pop("anchor")
            entry["range"]=[int(labels.get(p+a,0)) for p in "az"]
        pdf=(path/"main.pdf").read_bytes()
        with PDF_LOCK,fitz.open(stream=pdf,filetype="pdf") as doc:
            if not (pages := len(doc)): raise ValueError("未生成 PDF")
            for page in doc: page.get_pixmap(dpi=24)
        dest.mkdir(parents=True)
        (dest/"translation.pdf").write_bytes(pdf)
        with ZipFile(dest/"source.zip","w",ZIP_DEFLATED) as z:
            for name in ["main.tex",*assets]: z.write(path/name,name)
        return dict(version=version,index=index,pages=pages,sha=digest(pdf),source=digest((dest/"source.zip").read_bytes()),warnings=warnings)

