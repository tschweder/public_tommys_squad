"""The hidden checks of the Task `money-format`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest
import shop.money as m, shop.pricing as p
def test_same(): assert p.format_eur is m.format_eur
@pytest.mark.parametrize("c,s",[(2735,"27,35 €"),(5,"0,05 €"),(0,"0,00 €"),(-150,"-1,50 €"),(-5,"-0,05 €"),(100000,"1.000,00 €"),(123456789,"1.234.567,89 €"),(-123456789,"-1.234.567,89 €"),(99999,"999,99 €"),(100,"1,00 €")])
def test_fmt(c,s): assert m.format_eur(c)==s
@pytest.mark.parametrize("v",[True,1.5,"1",None])
def test_type(v):
    with pytest.raises(TypeError): m.format_eur(v)
