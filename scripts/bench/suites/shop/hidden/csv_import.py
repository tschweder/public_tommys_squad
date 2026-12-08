"""The hidden checks of the Task `csv-import`: derived from its acceptance criteria,
kept out of the project's repository, and shown to no Worker."""
import pytest, pathlib
from shop.csvio import load_products
def w(tmp_path, text, enc="utf-8"):
    p=tmp_path/"p.csv"; p.write_bytes(text.encode(enc)); return p
def t(ps): return [(p.sku,p.name,p.price_cents,p.vat_rate) for p in ps]
def test_bom(tmp_path): assert t(load_products(w(tmp_path,"sku,name,price_cents\nP1,Stift,150\n","utf-8-sig")))==[("P1","Stift",150,19)]
def test_ws(tmp_path): assert t(load_products(w(tmp_path," sku , name ,price_cents\n P1 , Stift , 150 \n")))==[("P1","Stift",150,19)]
def test_umlaut(tmp_path): assert t(load_products(w(tmp_path,"sku,name,price_cents\nP1,Größe,150\n")))[0][1]=="Größe"
def test_vat(tmp_path): assert t(load_products(w(tmp_path,"sku,name,price_cents,vat_rate\nP1,a,1,7\nP2,b,2,\n")))==[("P1","a",1,7),("P2","b",2,19)]
def test_blank(tmp_path): assert len(load_products(w(tmp_path,"sku,name,price_cents\n\nP1,a,1\n\nP2,b,2\n")))==2
@pytest.mark.parametrize("col,hdr",[("sku","name,price_cents\na,1\n"),("name","sku,price_cents\nP1,1\n"),("price_cents","sku,name\nP1,a\n")])
def test_missing(tmp_path,col,hdr):
    with pytest.raises(ValueError) as e: load_products(w(tmp_path,hdr))
    assert col in str(e.value)
@pytest.mark.parametrize("row",["P2,b,x","P2,b,-1","P2,b,1.5"])
def test_badprice(tmp_path,row):
    with pytest.raises(ValueError) as e: load_products(w(tmp_path,"sku,name,price_cents\nP1,a,1\n"+row+"\n"))
    assert "3" in str(e.value)
@pytest.mark.parametrize("v",["101","-1"])
def test_badvat(tmp_path,v):
    with pytest.raises(ValueError) as e: load_products(w(tmp_path,"sku,name,price_cents,vat_rate\nP1,a,1,"+v+"\n"))
    assert "2" in str(e.value)
def test_dup(tmp_path):
    with pytest.raises(ValueError) as e: load_products(w(tmp_path,"sku,name,price_cents\nP1,a,1\nP2,b,2\nP1,c,3\n"))
    assert "4" in str(e.value)
def test_str_path(tmp_path): assert len(load_products(str(w(tmp_path,"sku,name,price_cents\nP1,a,1\n"))))==1
