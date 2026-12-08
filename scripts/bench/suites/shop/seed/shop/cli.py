"""Command line: python3 -m shop.cli report products.csv order.txt"""
import argparse
import sys

from .csvio import load_products
from .models import Order
from .pricing import format_eur, order_gross_cents, order_net_cents, order_vat_cents


def read_order(path, products):
    by_sku = {p.sku: p for p in products}
    order = Order()
    with open(path) as handle:
        for line in handle:
            sku, qty = line.split()
            order.add(by_sku[sku], int(qty))
    return order


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shop")
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("report")
    report.add_argument("products")
    report.add_argument("order")
    args = parser.parse_args(argv)
    products = load_products(args.products)
    order = read_order(args.order, products)
    print("Netto:  " + format_eur(order_net_cents(order)))
    print("MwSt.:  " + format_eur(order_vat_cents(order)))
    print("Brutto: " + format_eur(order_gross_cents(order)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
