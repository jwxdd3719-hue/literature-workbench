"""Conservative two-column extraction with local figure preservation."""
import re
import unicodedata
import pymupdf as fitz


def columns(page):
    if (page.first_annot or page.first_widget or page.rotation
            or b"/ActualText" in page.read_contents() or page.rect.get_area()>2e6):
        return
    w,h=page.rect.width,page.rect.height
    # A single full-page Form is common in conference proceedings. Check its
    # stream as well as the page, and still verify the flattened painting operations.
    if (forms := page.get_xobjects()):
        if len(forms)!=1:return
        xref,_,parent,box=forms[0]
        if parent or not fitz.Rect(box).contains((2,2,w-2,h-2)):return
        if b"/ActualText" in (page.parent.xref_stream(xref) or b""):return
    mid=w/2
    blocks=page.get_text("dict",flags=0)["blocks"]
    if not 3<=len(blocks)<=180: return
    # Locate captions below top-of-column graphics. Keep the actual chart locally.
    zones=[]
    for b in blocks:
        x,y,r,t=b["bbox"]
        first="".join(s["text"] for l in b["lines"][:2] for s in l["spans"])
        if y<h*.45 and re.match(r"^(?:Fig(?:ure)?\.?|Table)\s*\d+",first,re.I):
            if x<mid<r: return
            left,right=(0,mid+5) if x<mid else (mid+5,w)
            if any(z[0]==left for z,_,_ in zones): return
            zones.append((fitz.Rect(left,0,right,y-1),b,first.lower().startswith("table")))
    def inside(rect):
        return any(z.contains(rect) for z,_,_ in zones)
    marks=[]
    fractions=[]
    for kind,box in page.get_bboxlog():
        if kind=="fill-text":continue
        if kind not in ("stroke-path","fill-path","fill-image","fill-imgmask"):return
        if inside(box):
            marks.append(fitz.Rect(box))
            continue
        x,y,r,t=box
        if kind in ("stroke-path","fill-imgmask") and t-y<2:
            if r-x<25: fractions.append((x,y,r))
            elif y<h*.80: return
        else:return
    for path in page.get_drawings(extended=True):
        if path["type"]=="clip":
            clip=path["scissor"]
            if not inside(clip) and not clip.contains((2,2,w-2,h-2)):return
    for s in page.get_texttrace():
        if (s["type"]!=0 or s["opacity"]<.99 or s["layer"] or not page.rect.contains(s["bbox"])
                or len(s["color"]) not in (1,3) or min(s["color"])>.65
                or any(c[1]==0 for c in s["chars"])):return
        if not inside(s["bbox"]) and (s["dir"]!=(1,0) or s["size"]<5):return
        if len(s["color"])==3 and sum(s["color"])>1.9:return
    crops={}
    skip=set()
    for zone,cap,table in zones:
        bounds=fitz.Rect()
        for mark in marks:
            if zone.contains(mark):bounds |= mark
        if not bounds: return
        for b in blocks:
            if zone.contains(b["bbox"]):
                if b["bbox"][3]-b["bbox"][1]>30 and not table and len(b["lines"])>6:return
                bounds |= fitz.Rect(b["bbox"])
                if not table:skip.add(id(b))
        if bounds.width<w*.12 or bounds.height<20:return
        crops[id(cap)]=[max(0,(bounds.x0-2)/w),max(0,(bounds.y0-2)/h),
                        min(1,(bounds.x1+2)/w),min(1,(bounds.y1+2)/h)]
    cols=[[],[]]
    spanning=[]
    for b in blocks:
        if id(b) in skip:continue
        x,y,r,t=b["bbox"]
        lines=[]
        for line in b["lines"]:
            if line["dir"]!=(1,0):return
            text=""
            for span in line["spans"]:
                word=span["text"]
                if span["flags"]&1 and word.strip():
                    if not word.strip().isdigit():return
                    word=word.translate(str.maketrans("0123456789","⁰¹²³⁴⁵⁶⁷⁸⁹"))
                text+=word
            lines.append(text.strip())
        for fx,fy,fr in fractions[:]:
            if not (x-2<=fx<r+2 and y<fy<t):continue
            pair=[i for i,l in enumerate(b["lines"]) if fx-2<=l["bbox"][0]<=fr and
                  abs(l["bbox"][1]-fy)<12 and lines[i].isdigit()]
            if len(pair)!=2 or pair[1]!=pair[0]+1:return
            i,j=pair
            lines[i]=lines[i]+"/"+lines[j]
            lines[j]=""
            fractions.remove((fx,fy,fr))
        if not (value := "\n".join(filter(None,lines))):continue
        if y>h*.90 and value.isdigit(): continue
        if re.search(r"[�∑∫√]|[\ue000-\uf8ff]",value):return
        value=value.translate(str.maketrans({"ﬁ":"fi","ﬂ":"fl","ﬀ":"ff","ﬃ":"ffi","ﬄ":"ffl"}))
        item=(y,t,value,crops.get(id(b)))
        if x<mid-6 and r>mid+6:spanning.append(item)
        else:cols[int(x>=mid-6)].append(item)
    if fractions or not all(cols):return
    start=min(a[0] for col in cols for a in col)
    end=max(a[1] for col in cols for a in col)
    head=[a for a in spanning if a[1]<=start]
    foot=[a for a in spanning if a[0]>=end]
    if len(head)+len(foot)!=len(spanning):return
    sources=[]
    figures={}
    for col in [head,*cols,foot]:
        bottom=0
        for y,t,value,crop in sorted(col,key=lambda a:a[0]):
            if y<bottom-3:return
            bottom=t
            sources.append(value)
            if crop:figures[len(sources)]=crop
    # Reconnect a single word split at a column break, even across a floating caption.
    for i,value in enumerate(sources):
        if not re.search(r"[a-z]{2,}-$",value):continue
        j=i+1
        while j<len(sources) and j+1 in figures:j+=1
        if j<len(sources) and re.match(r"^[a-z]+ ",sources[j]):
            word,rest=sources[j].split(" ",1)
            sources[i]=value[:-1]+word
            sources[j]=rest
    raw=" ".join(sources)
    if not 350<=len(raw)<=10000 or len(sources)>48 or len(re.findall("[A-Za-z]{3,}",raw))<40:return
    if any(unicodedata.category(c) in ("Co","Cf","Cn") for c in raw):return
    return sources,figures

