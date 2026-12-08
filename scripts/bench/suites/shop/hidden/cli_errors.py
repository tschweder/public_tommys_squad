"""The hidden checks of the Task `cli-errors`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import json, pytest
from shop.cli import main
def files(tmp_path, order, products="sku,name,price_cents\nB1,Buch,1000\n"):
    p=tmp_path/"p.csv"; p.write_text(products,encoding="utf-8"); o=tmp_path/"o.txt"; o.write_text(order,encoding="utf-8"); return str(p),str(o)
def test_skip(tmp_path,capsys):
    p,o=files(tmp_path,"\n# c\nB1 2\n\n"); assert main(["report",p,o])==0; assert "Brutto: 23,80 €" in capsys.readouterr().out
def test_unknown(tmp_path,capsys):
    p,o=files(tmp_path,"B1 1\nZZ9 1\n"); assert main(["report",p,o])==2
    c=capsys.readouterr(); assert c.out=="" and "unbekannte Artikelnummer" in c.err and "ZZ9" in c.err and "2" in c.err
@pytest.mark.parametrize("line",["B1","B1 x","B1 0","B1 -2","B1 1 2","B1 1.5"])
def test_badline(tmp_path,capsys,line):
    p,o=files(tmp_path,"B1 1\n"+line+"\n"); assert main(["report",p,o])==2
    c=capsys.readouterr(); assert "2" in c.err and c.out==""
def test_json(tmp_path,capsys):
    p,o=files(tmp_path,"B1 2\n"); assert main(["report","--json",p,o])==0
    assert json.loads(capsys.readouterr().out)=={"net_cents":2000,"vat_cents":380,"gross_cents":2380}
