"""The hidden checks of the Task `inventory-rules`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest
from shop.inventory import Inventory
def test_oversell():
    i=Inventory(); i.add_stock("P1",5)
    with pytest.raises(ValueError): i.reserve("P1",6)
    assert i.available("P1")==5
def test_exact():
    i=Inventory(); i.add_stock("P1",5); i.reserve("P1",5); assert i.available("P1")==0
    with pytest.raises(ValueError): i.reserve("P1",1)
def test_release_too_much():
    i=Inventory(); i.add_stock("P1",5); i.reserve("P1",2)
    with pytest.raises(ValueError): i.release("P1",3)
    assert i.available("P1")==3
def test_release_unknown():
    with pytest.raises(ValueError): Inventory().release("X",1)
@pytest.mark.parametrize("q",[0,-1,1.5,True])
@pytest.mark.parametrize("m",["add_stock","reserve","release"])
def test_bad_q(q,m):
    i=Inventory(); i.add_stock("P1",5); i.reserve("P1",2)
    with pytest.raises(ValueError): getattr(i,m)("P1",q)
    assert i.available("P1")==3
def test_unknown(): assert Inventory().available("Z")==0
