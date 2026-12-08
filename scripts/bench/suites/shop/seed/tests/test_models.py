from shop.models import LineItem, Order, Product

PEN = Product("P1", "Stift", 150)
PAD = Product("P2", "Block", 299, vat_rate=7)


def test_line_item_net():
    assert LineItem(PEN, 3).net_cents() == 450


def test_order_add_merges_same_sku():
    order = Order()
    order.add(PEN, 2)
    order.add(PAD)
    order.add(PEN, 1)
    assert [(i.product.sku, i.quantity) for i in order.items] == [("P1", 3), ("P2", 1)]
