"""The hidden checks of the Task `order-quantity`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest
from shop.models import Order, Product
P=Product("P1","a",100)
@pytest.mark.parametrize("q",[0,-1,1.5,"2",True])
def test_bad(q):
    o=Order(); o.add(P,2)
    with pytest.raises(ValueError): o.add(P,q)
    assert [(i.product.sku,i.quantity) for i in o.items]==[("P1",2)]
def test_bad_new():
    o=Order()
    with pytest.raises(ValueError): o.add(P,0)
    assert o.items==[]
def test_default_merge():
    o=Order(); o.add(P); o.add(P,3); assert [(i.product.sku,i.quantity) for i in o.items]==[("P1",4)]
