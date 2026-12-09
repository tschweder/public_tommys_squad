import io

from ledger import csvexport
from sample import sample_journal


def test_export_writes_a_row_per_line():
    text = csvexport.export_journal(sample_journal())
    lines = text.splitlines()
    assert lines[0] == "number,day,text,account,cents"
    assert lines[1] == "1,2026-03-02,Einlage,1200,500000"
    assert lines[2] == "1,2026-03-02,Einlage,2000,-500000"
    assert len(lines) == 1 + 10


def test_export_writes_to_a_stream_too():
    out = io.StringIO()
    text = csvexport.export_journal(sample_journal(), out)
    assert out.getvalue() == text
