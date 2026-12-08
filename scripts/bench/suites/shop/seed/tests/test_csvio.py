from shop.csvio import load_products


def test_load_products(tmp_path):
    path = tmp_path / "p.csv"
    path.write_text("sku,name,price_cents\nP1,Stift,150\nP2,Block,299\n", encoding="utf-8")
    products = load_products(path)
    assert [(p.sku, p.name, p.price_cents) for p in products] == [("P1", "Stift", 150), ("P2", "Block", 299)]
