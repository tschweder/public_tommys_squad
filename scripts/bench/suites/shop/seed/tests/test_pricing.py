from shop.models import Order, Product
from shop.pricing import format_eur, order_gross_cents, order_net_cents, order_vat_cents

BOOK = Product("B1", "Buch", 1000, vat_rate=7)
CABLE = Product("C1", "Kabel", 500)


def make_order():
    order = Order()
    order.add(BOOK, 2)
    order.add(CABLE, 1)
    return order


def test_totals():
    order = make_order()
    assert order_net_cents(order) == 2500
    assert order_vat_cents(order) == 140 + 95
    assert order_gross_cents(order) == 2735


def test_format_eur():
    assert format_eur(2735) == "27,35 €"
    assert format_eur(5) == "0,05 €"
