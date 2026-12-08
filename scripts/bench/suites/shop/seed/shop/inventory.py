"""Stock keeping."""


class Inventory:
    def __init__(self):
        self._stock = {}
        self._reserved = {}

    def add_stock(self, sku, quantity):
        self._stock[sku] = self._stock.get(sku, 0) + quantity

    def available(self, sku):
        return self._stock.get(sku, 0) - self._reserved.get(sku, 0)

    def reserve(self, sku, quantity):
        if self.available(sku) < 0:
            raise ValueError(f"not enough stock for {sku}")
        self._reserved[sku] = self._reserved.get(sku, 0) + quantity

    def release(self, sku, quantity):
        self._reserved[sku] = self._reserved.get(sku, 0) - quantity
