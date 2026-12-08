"""Price calculations. All amounts are integer cents."""


def line_vat_cents(item):
    return round(item.net_cents() * item.product.vat_rate / 100)


def order_net_cents(order):
    return sum(item.net_cents() for item in order.items)


def order_vat_cents(order):
    return sum(line_vat_cents(item) for item in order.items)


def order_gross_cents(order):
    return order_net_cents(order) + order_vat_cents(order)


def format_eur(cents):
    euros = cents // 100
    rest = cents % 100
    return f"{euros},{rest:02d} €"
