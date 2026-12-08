"""The hidden checks of the Task `discount-codes`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest
from shop.models import Order, Product
from shop.pricing import order_total_cents, order_gross_cents
from shop.discounts import discount_cents
def order():
    o=Order(); o.add(Product("B1","Buch",1000,vat_rate=7),2); o.add(Product("C1","Kabel",500),1); return o
def test_none(): assert order_total_cents(order())==order_gross_cents(order())==2735
def test_save10(): assert order_total_cents(order(),"SAVE10")==2461
def test_minus5(): assert order_total_cents(order(),"MINUS5")==2235
def test_ci(): assert order_total_cents(order()," save10 ")==2461 and order_total_cents(order(),"Minus5")==2235
def test_floor():
    o=Order(); o.add(Product("X","x",252,vat_rate=19),1)  # gross 252+48=300
    assert order_gross_cents(o)==300 and order_total_cents(o,"MINUS5")==0
def test_dc():
    assert discount_cents("SAVE10",2735)==274 and discount_cents("SAVE10",2734)==273 and discount_cents("MINUS5",300)==300 and discount_cents("MINUS5",1000)==500
@pytest.mark.parametrize("c",["BOGUS",""," "])
def test_bad(c):
    with pytest.raises(ValueError) as e: order_total_cents(order(),c)
    if c.strip(): assert c in str(e.value)
