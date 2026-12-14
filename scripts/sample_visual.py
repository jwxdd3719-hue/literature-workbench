"""Make a deliberately synthetic, hand-authored pagination fixture without a model."""
import sys, shutil, json
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pdf.visual_tex import compile_pdf, artifact, validate
from app.visual_input import fitz

def example(out):
    out.mkdir(exist_ok=True)
    pairs=[
        [("title","When is a direct link worthwhile?","直接连接何时值得建立？"),
         ("publication","A. Lin and J. Chen | Synthetic example | November 2026","A. Lin　J. Chen　　2026 年 11 月　　合成排版示例"),
         ("abstract","We compare a triangle with a network missing one edge. Links require mutual consent.","摘要　比较三角形网络与缺少一条边的路径网络。只有双方均同意时才能建立连接。以下算例说明，缩短路径并不一定足以补偿新增的维护成本。"),
         ("section","1  Setup","1　模型与假设"),
         ("body","A, B and C form a path. A and C consider a link. The benefit depends on","设三个节点 $A,B,C$ 依次相连。端点 $A$ 和 $C$ 正在考虑直接连接。对任一端点而言，收益取决于")],
        [("body","the shortest distance d. Each node pays c per direct link. Distance d gives benefit delta to the power d.","到达其他节点的最短距离 $d$。若 $0<\\delta<1$，距离为 $d$ 的另一节点带来收益 $\\delta^d$。每条直接连接给其每个端点带来的维护成本为 $c$。"),
         ("section","2  Net gain","2　净收益的变化"),
         ("body","Only the distance between the endpoints changes. The change in utility is delta minus delta squared minus c.","新增一条边只改变两个端点之间的距离。由此得到端点 $i$ 的净收益变化\\footnote{中间节点与另外两个节点之间的距离始终为 1。}"),
         ("formula","Change in payoff (1)",r"\begin{equation}\Delta u_i=\delta-\delta^2-c,\qquad i\in\{A,C\}.\tag{1}\end{equation}"),
         ("body","Both endpoints gain if and only if c is below the threshold.","因此，双方均严格获益的充要条件是 $c<\\delta(1-\\delta)$。当成本等于阈值时，双方都不会严格获益。")],
        [("section","3  A numerical example","3　数值示例"),
         ("body","Set delta to 0.6. The gross benefit equals 0.24.","取 $\\delta=0.6$，缩短路径带来的收益为 $0.24$。表 1 给出三种成本下的净收益变化。"),
         ("table","Table 1. Costs of .10, .24 and .30 give .14, 0 and -.06.",r"""\begin{longtable}{lrrl}
\toprule 表 1　情形 & 维护成本 $c$ & 净收益变化 & 端点判断\\
\midrule\endhead
低成本 & 0.10 & 0.14 & 严格获益\\
临界值 & 0.24 & 0.00 & 无差异\\
高成本 & 0.30 & $-0.06$ & 净损失\\
\bottomrule\end{longtable}"""),
         ("body","This does not establish stability under link deletion.","这一比较仅涉及加边决策。若要判定网络是否稳定，还需检验删除已有连接的激励。")]]
    rows=[]
    with fitz.open() as doc:
        for n,items in enumerate(pairs,1):
            page=doc.new_page()
            blocks=[]
            for j,(role,en,zh) in enumerate(items,1):
                page.insert_textbox(fitz.Rect(55,65+100*j,530,160+100*j),en,fontsize=14 if role in ("title","section") else 11)
                b=dict(id=f"P{n:03d}-B{j:02d}",source=en,role=role,tex=zh,join="new_paragraph")
                if n==2 and j==1: b.update(join="continue",prev="P001-B05",rev=1)
                blocks.append(b)
            rows.append(dict(page=n,state="已完成",rev=1,data=validate(dict(page=n,blocks=blocks),n)))
        data=doc.tobytes()
    (out/"original.pdf").write_bytes(data)
    with TemporaryDirectory() as tmp:
        d=compile_pdf(Path(tmp),1,data,rows)
        for name in ("translation.pdf","source.zip"):
            shutil.copyfile(artifact(Path(tmp),1,d["version"])/name,out/name)
        (out/"index.json").write_text(json.dumps(d,ensure_ascii=False,indent=2),"utf8")
        print("Sample 3 ->",d["pages"])
        with fitz.open(out/"translation.pdf") as doc:
            for i,p in enumerate(doc,1):
                p.get_pixmap(dpi=86).save(out/f"page-{i}.png")

if __name__=="__main__": example(Path(sys.argv[1]))

