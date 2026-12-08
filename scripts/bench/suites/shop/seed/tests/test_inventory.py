from shop.inventory import Inventory


def test_add_reserve_release():
    inv = Inventory()
    inv.add_stock("P1", 10)
    inv.reserve("P1", 4)
    assert inv.available("P1") == 6
    inv.release("P1", 4)
    assert inv.available("P1") == 10


def test_unknown_sku_has_nothing():
    assert Inventory().available("X") == 0
