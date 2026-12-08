"""Read product lists from CSV."""
import csv

from .models import Product


def load_products(path):
    products = []
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            products.append(Product(row["sku"], row["name"], int(row["price_cents"])))
    return products
