import pytest
from app.pdf.visual_tex import safe, typeset_fragment, normalize_page

def test_math_notation():
    for expr in (r"\Leftarrow",r"\liminf_{t}",r"\mathop{=}\limits^{d}",r"N\backslash\{i\}"):
        assert safe(expr)==expr
    with pytest.raises(ValueError):
        safe(r"\mathop{\input{file}}")
    obj={"blocks":[{"tex":r"\boldsymbol{\p}"}]}
    normalize_page(obj)
    assert obj["blocks"][0]["tex"]==r"\boldsymbol{p}"

def test_prime_exponents():
    expr=r"$fl'_{l}^{es}$ $\hat{u}'_{h}^{ps}$ $x'^2$ $x'_i$"
    result=typeset_fragment(expr)
    assert result==r"$fl'{}_{l}^{es}$ $\hat{u}'{}_{h}^{ps}$ $x'{}^2$ $x'_i$"
    assert typeset_fragment(result)==result
