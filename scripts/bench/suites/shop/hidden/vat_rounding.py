"""The hidden checks of the Task `vat-rounding`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest
from shop.models import LineItem, Order, Product
from shop.pricing import line_vat_cents, order_vat_cents, order_gross_cents
def li(net, rate): return LineItem(Product("X","x",net,vat_rate=rate),1)
@pytest.mark.parametrize("net,rate,v",[(150,19,29),(1250,1,13),(50,19,10),(1,19,0),(1005,7,70),(250,7,18),(0,19,0),(100,0,0),(100,100,100)])
def test_round(net,rate,v): assert line_vat_cents(li(net,rate))==v
@pytest.mark.parametrize("rate",[-1,101,7.5,"7",None])
def test_bad_rate(rate):
    with pytest.raises(ValueError): line_vat_cents(li(100,rate))
def test_sum():
    o=Order(); o.add(Product("A","a",150),1); o.add(Product("B","b",1250,vat_rate=1),1)
    assert order_vat_cents(o)==42 and order_gross_cents(o)==1400+42
def test_big(): assert line_vat_cents(li(10**15+50, 19))== (19*(10**15+50)+50)//100
