from shop.cli import main


def test_report(tmp_path, capsys):
    products = tmp_path / "p.csv"
    products.write_text("sku,name,price_cents\nB1,Buch,1000\n", encoding="utf-8")
    order = tmp_path / "o.txt"
    order.write_text("B1 2\n", encoding="utf-8")
    assert main(["report", str(products), str(order)]) == 0
    out = capsys.readouterr().out
    assert "Netto:  20,00 €" in out
    assert "Brutto: 23,80 €" in out
