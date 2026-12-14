import pytest
from app import paragraph_review as pr

def fixture(text="结果可能增加。",src="Results may increase."):
    i=dict(id="A",tex=text,source=src,role="body",locked=False,rev=1,page=1)
    s=dict(rows=[dict(data=dict(blocks=[i]))])
    ctx=dict(index=[i],snapshot="v",original="src")
    items,links,tasks=pr.prepare(s,ctx)
    return s,ctx,items,links,tasks

@pytest.mark.parametrize("old,new",[("结果",""),("1和2","2和1"),("增长","增长…"),("值","$x$"),("公式","\\input{a}"),("大量内容不可删除","少"),("BLEU","Bleu")])
def test_reject(old,new):
    with pytest.raises(ValueError):pr.guard(old,new)

def test_apply():
    s,ctx,it,links,tasks=fixture()
    edit=dict(id="A",old="增加",new="降低",reason="evidence")
    props,w=pr.candidates(it,links,tasks,[dict(edits=[edit,edit,dict(edit,id="B")])])
    assert len(w)==1 and len(props)==2
    assert not pr.finish(ctx,it,links,props,[],dict(approve=[],issues=[]))["changes"]
    s["review"]=r=pr.finish(ctx,it,links,props,w,dict(approve=["C1","C2"],issues=[]))
    assert len(r["changes"])==1
    assert pr.materialize(s,ctx,r["changes"])[0]["tex"]=="结果可能降低。"
    with pytest.raises(ValueError):pr.materialize(s,ctx,r["changes"]*2)
    ctx["index"][0]["rev"]=2
    with pytest.raises(ValueError):pr.materialize(s,ctx,r["changes"])

def test_limits():
    s,c,it,links,t=fixture("甲$甲$甲")
    for old in ["甲","乙"]:
        assert not pr.candidates(it,links,t,[dict(edits=[dict(id="A",old=old,new="丙",reason="r")])])[0]
    with pytest.raises(ValueError):pr.candidates(it,links,t,[dict()])
    with pytest.raises(ValueError):pr.finish(c,it,links,[],[],dict(approve=[]))
    assert not fixture(src="sample human scores: 3")[4]
    assert pr.context_risk(dict(id="A",old="部分人",new="人群"),{"A":it[0]})

def test_links():
    a=fixture("他认为","He believes")[2][0]
    b=dict(a,id="B",tex="这可行。",source="it works.",page=2)
    assert pr.seams([a,b])
    assert not pr.seams([a,dict(b,locked=True)])
    assert not pr.seams([a,dict(b,page=3)])
    assert not pr.seams([a,dict(b,role="section")])
    assert not pr.seams([a,dict(b,id="X",role="figure",locked=True),b])
    assert pr.seams([dict(a,role="reference",tex="Comput-",source="Comput-"),dict(b,role="reference",tex="ing.")])

def test_review_layout_compatibility(tmp_path):
    from zipfile import ZipFile
    from app import visual as v
    from app.pdf.visual_tex import typeset_fragment,safe
    text=r"● 说明"+r"\begin{tabular}{l}A\end{tabular}"
    assert typeset_fragment(text)==r"\textbullet{} 说明\wbfit{\begin{tabular}{l}A\end{tabular}}"
    assert safe(r"$\begin{array}{c}a\end{array}$")
    with pytest.raises(ValueError):safe(r"\begin{array}{c}\input{a}\end{array}")
    version="b"*32
    path=v.artifact(tmp_path,1,version)
    path.mkdir(parents=True)
    index=dict(id="P001-B01",rev=1,page=1,locked=False,range=[1,1])
    draft=dict(version=version,complete=True,index=[index],scope=[1],warnings=[])
    row=dict(page=1,state="已完成",rev=1,data=dict(blocks=[dict(index,tex=text,role="table",join="standalone",source="table")]))
    s=dict(pid=1,draft=draft,rows=[row],terms="")
    for body in (text,typeset_fragment(text),text.replace("说明","其他")):
        with ZipFile(path/"source.zip","w") as z:
            z.writestr("main.tex",r"\begin{document}"+body+r"\end{document}")
        draft["source"]=v.digest((path/"source.zip").read_bytes())
        if "其他" in body:
            with pytest.raises(v.RequestError):v.review_material(tmp_path,s,b"")
        else:
            assert v.review_material(tmp_path,s,b"")[1]["index"][0]["tex"]==text
