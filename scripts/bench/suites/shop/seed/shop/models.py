"""Domain objects for the shop."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Product:
    sku: str
    name: str
    price_cents: int
    vat_rate: int = 19  # percent


@dataclass
class LineItem:
    product: Product
    quantity: int

    def net_cents(self):
        return self.product.price_cents * self.quantity


@dataclass
class Order:
    items: list = field(default_factory=list)

    def add(self, product, quantity=1):
        for item in self.items:
            if item.product.sku == product.sku:
                item.quantity += quantity
                return
        self.items.append(LineItem(product, quantity))
