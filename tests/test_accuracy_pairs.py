"""Frozen synthetic minimal pairs. The answer key is independent of production validation."""
import json
from app import tex_planning as planning
from app.pdf import tex_writer

cite = "(Adams et al., 2018; Baker et al., 2019; Clark et al., 2020)"
pairs = [
("引用归属","Prior studies agree "+cite,"先前研究结论一致"+cite,"先前研究结论一致"+cite.replace("Clark","Chen")),
("显著性","We found no significant difference.","未发现显著差异。","证明没有差异。"),
("相关","X is associated with Y.","X 与 Y 相关。","X 导致 Y。"),
("百分点","It increased by 2 percentage points.","上升了 2 个百分点。","上升了 2%。"),
("方向","Prices increased by 3%.","价格上涨了 3%。","价格下降了 3%。"),
("数字","The sample contains 312 firms.","样本包含 312 家企业。","样本包含 321 家企业。"),
("限定","It may improve welfare.","这可能改善福利。","这一定会改善福利。"),
("术语","The marginal cost falls.","边际成本下降。","平均成本下降。"),
("漏译","We report the average treatment effect for each group. "*12,"我们报告各组的平均处理效应。"*12,"结果。"),
("照抄","The synthetic example is used for local testing.","该合成示例用于本地测试。","示例 The synthetic example is used for local testing."),
("重复","We estimate the effect separately for every group.","我们为各组分别估计这一影响。","我们在研究过程中对每一个独立的样本组分别估计了这一影响。"*2),
("符号","The slope is -0.25.","斜率为 -0.25。","斜率为 0.25。"),
("等价表达","We found no significant difference.","差异未达到统计显著水平。","差异达到统计显著水平。"),
("公式","Estimate [[LW0001]].","估计 [[LW0001]]。","估计 [[LW0002]]。"),
]

def test_pairs():
    results = []
    for name, source, good, bad in pairs:
        item = dict(kind="body",source=source, markers={"[[LW0001]]":[] } if name=="公式" else {})
        row = [name]
        for candidate in (good,bad):
            try:
                planning.check_content(item,tex_writer.validate_fragment(item,candidate))
                row.append("放行")
            except ValueError:
                row.append("拦截")
        results.append(row)
    print(json.dumps(results, ensure_ascii=False))
    assert all(row[1]=="放行" for row in results)
    assert all(bad=="拦截" for name,_,bad in results if name in {"引用归属","数字","符号","百分点","漏译","照抄","重复","公式"})



def test_citation_boundaries():
    from app.body_text import mask
    import pytest
    value="Smith et al. (2019) document a decrease."
    m=mask(value,[])
    item=dict(source=value,prompt_source=m.for_model(m.text),markers=m.markers)
    planning.check_content(item,"Smith et al. [[LW0001]] 记录了下降趋势。")
    with pytest.raises(ValueError):
        planning.check_content(item,"Clark et al. [[LW0001]] 记录了下降趋势。")
    planning.check_content(dict(source="In 2019, prices rose."),"2019 年价格上涨。")
