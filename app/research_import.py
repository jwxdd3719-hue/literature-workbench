"""Bounded, inert outline and spreadsheet reader. No Excel runtime or external relationships."""
import csv
import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath

from .errors import invalid_if
from .organization import name_key

PATH_COLUMNS = ("领域", "一级", "二级", "细分词")
ATTRIBUTE_COLUMNS = ("英文名", "定义", "包含词", "排除词", "别名", "状态", "外部编号", "研究边界", "判断规则")
COLUMNS = PATH_COLUMNS + ATTRIBUTE_COLUMNS
EXCHANGE_COLUMNS = ("体系来源", "基准版本", "节点编号", "父节点编号")
EXCHANGE_KEYS = ("source", "base", "id", "parent")
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def table_rows(rows, numbered=False):
    yield COLUMNS + (EXCHANGE_COLUMNS if numbered else ())
    for row in rows:
        attrs = row["attrs"] | {"状态": "启用" if row["active"] else "停用"}
        path = tuple(row["path"])
        columns = path + ("",) * (len(PATH_COLUMNS) - len(path)) + tuple(
            attrs.get(key, "") for key in ATTRIBUTE_COLUMNS
        )
        if numbered:
            identifier = row.get("exchange", {})
            columns += tuple(identifier.get(key) or "" for key in EXCHANGE_KEYS)
        yield columns


def write_workbook(rows, numbered=True, scope=None):
    """Write one worksheet. All values are literal text, including formula-like strings."""
    sheet = ET.Element("worksheet", xmlns=SHEET_NS)
    data = ET.SubElement(sheet, "sheetData")
    for index, values in enumerate(table_rows(rows, numbered), 1):
        row = ET.SubElement(data, "row", r=str(index))
        for column, value in enumerate(values):
            if value == "": continue
            cell = ET.SubElement(row, "c", r=f"{chr(65+column)}{index}", t="inlineStr")
            string = ET.SubElement(cell, "is")
            ET.SubElement(string, "t", {"xml:space": "preserve"}).text = str(value)
    output = io.BytesIO()
    names = ""
    if scope:
        source, base = scope
        invalid_if(not re.fullmatch(r"[a-f0-9]{32}",source) or type(base) is not int or base < 0, "无效的导出基准")
        names = ('<definedNames>'
                 f'<definedName name="WorkbenchExchangeSource">"{source}"</definedName>'
                 f'<definedName name="WorkbenchExchangeBase">{base}</definedName>'
                 '</definedNames>')
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>')
        z.writestr("_rels/.rels", f'<Relationships xmlns="{PACKAGE_REL}">'
            f'<Relationship Id="rId1" Type="{OFFICE_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{SHEET_NS}" xmlns:r="{OFFICE_REL}">'
            f'<sheets><sheet name="分类体系" sheetId="1" r:id="rId1"/></sheets>{names}</workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PACKAGE_REL}">'
            f'<Relationship Id="rId1" Type="{OFFICE_REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet, encoding="utf-8", xml_declaration=True))
    return output.getvalue()


TEMPLATE_EXAMPLES = (
    {"path": ["示例领域", "示例主题", "示例二级", "示例细分词"], "active": 1,
     "attrs": {"英文名": "Example term", "定义": "可替换为本库细分词定义"}},
    {"path": ["示例领域", "另一项主题"], "active": 1, "attrs": {}},
)


def workbook(data, scope=None):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries = z.infolist()
        if (len(entries)>300 or len({i.filename.casefold() for i in entries}) != len(entries)
                or sum(i.file_size for i in entries)>16_000_000):
            raise ValueError("工作簿解压后过大")
        sheets = []
        for i in entries:
            p = PurePosixPath(i.filename)
            if p.is_absolute() or ".." in p.parts or "\\" in i.filename or ":" in i.filename or i.filename.endswith(".bin"):
                raise ValueError("工作簿含宏或非法路径")
            invalid_if(i.filename.endswith(".rels") and b"external" in z.read(i).lower(), "请去除外部链接")
            if re.fullmatch(r"xl/worksheets/sheet\d+.xml",i.filename):
                sheets.append(i.filename)
        invalid_if(len(sheets)!=1, "请将目标表单独保存为一个工作簿")
        def xml(name):
            data = z.read(name).decode("utf-8-sig")
            invalid_if("<!" in data, "工作簿包含不支持的 XML 声明")
            return ET.fromstring(data)
        def text(n):
            return "".join(t.text or "" for t in n.iterfind(".//{*}t"))
        if scope is not None and "xl/workbook.xml" in z.namelist():
            names = {item.get("name"):item.text or "" for item in xml("xl/workbook.xml").iterfind(
                "./{*}definedNames/{*}definedName")}
            source = re.fullmatch(r'"([a-f0-9]{32})"', names.get("WorkbenchExchangeSource",""))
            base = re.fullmatch(r"[0-9]{1,10}", names.get("WorkbenchExchangeBase",""))
            if source and base:
                scope.update(source=source[1],base=int(base[0]))
        shared = [text(x) for x in xml("xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in z.namelist() else []
        row_numbers = set()
        for row in xml(sheets[0]).iterfind(".//{*}row"):
            number = int(row.get("r","0"))
            invalid_if(number <= 0 or number in row_numbers, "工作簿行号无效或重复")
            row_numbers.add(number)
            values = [""]*(len(COLUMNS)+len(EXCHANGE_COLUMNS))
            used = set()
            formula = False
            for cell in row.findall("{*}c"):
                ref = cell.get("r","")
                if not re.fullmatch("[A-Q][0-9]+",ref) or ref[1:] != row.get("r") or ref in used:
                    raise ValueError("工作簿列超限或单元格编号冲突")
                used.add(ref)
                v = cell.findtext("{*}v","")
                if cell.find("{*}f") is not None:
                    formula = True
                    v = "=" + (cell.findtext("{*}f") or "")
                elif cell.get("t")=="s":
                    index = int(v)
                    invalid_if(not 0 <= index < len(shared), "无效的共享文本编号")
                    v = shared[index]
                elif cell.get("t")=="inlineStr":
                    v = text(cell)
                values[ord(ref[0])-65] = v
            yield number,values,formula


def preview(data, fmt, indent=2, scope=None):
    invalid_if(len(data)>3_000_000 or indent not in (2,4,8), "输入过大或缩进无效")
    result, seen, stack = [],set(),[]
    if fmt=="xlsx":
        rows = workbook(data, scope)
    else:
        s = data.decode("utf-8-sig")
        if fmt=="json":
            doc=json.loads(s)
            invalid_if(doc["schema"]!=1, "体系版本不支持")
            rows=enumerate(doc["rows"],1)
        elif fmt=="csv":
            rows=enumerate(csv.reader(io.StringIO(s),strict=True),1)
        else:
            rows=enumerate(s.splitlines(),1)
        rows = ((i, raw, False) for i, raw in rows)
    style=None
    for i,raw,formula in rows:
        invalid_if(len(result)>=5000, "每次最多 5000 行")
        error=""
        attrs={}
        exchange=None
        active=1
        active_supplied=False
        if fmt=="json":
            parts=raw["path"]
            active=raw.get("active",1)
            active_supplied="active" in raw
            attrs=raw.get("attrs",{})
            exchange=raw.get("exchange")
        elif fmt in ("csv","xlsx"):
            if not any(raw) or raw[:2]==["领域","一级"]:
                continue
            if (len(raw)>len(COLUMNS)+(len(EXCHANGE_COLUMNS) if fmt=="xlsx" else 0) or formula
                    or (fmt=="csv" and any(v.lstrip().startswith(("=","+","-","@")) for v in raw))):
                error="公式或额外列，需人工处理"
            parts=[v.strip() for v in raw[:4]]
            while parts and not parts[-1]:
                parts.pop()
            attrs={k:v for k,v in zip(ATTRIBUTE_COLUMNS,raw[4:]) if v}
            active_supplied="状态" in attrs
            active=int(attrs.pop("状态","启用") not in ("停用","0"))
            if fmt=="xlsx" and any(raw[len(COLUMNS):]):
                exchange=dict(zip(EXCHANGE_KEYS,raw[len(COLUMNS):]))
        else:
            if not raw.strip(): continue
            prefix=raw[:len(raw)-len(raw.lstrip())]
            current="tab" if "\t" in prefix else "space"
            if prefix:
                style=style or current
            if prefix and (style!=current or (" " in prefix and "\t" in prefix) or (current=="space" and len(prefix)%indent)):
                error="缩进混用或非整级"
            depth=len(prefix) if current=="tab" else len(prefix)//indent
            name=raw.strip()
            if fmt=="md":
                heading=re.match(r"^(#+)\s+",name)
                if heading:
                    depth=len(heading[1])-1
                name=re.sub(r"^(?:#+|[-*+]|\d+\.)\s+","",name)
            if depth>len(stack):
                error="缺少父级"
            parts=stack[:depth]+[name]
            stack=stack[:depth] if error or depth>3 else parts
        if not 1<=len(parts)<=4 or any(not name_key(v) or len(v)>240 for v in parts):
            error=error or "缺级、名称过长或超过三级主题"
        key=tuple(map(name_key,parts))
        row=dict(line=i,raw=raw,path=parts,error=error,duplicate=key in seen,attrs=attrs,active=active)
        if exchange is not None:
            row["exchange"]=exchange
            row["active_supplied"]=active_supplied
        result.append(row)
        seen.add(key)
    return result
