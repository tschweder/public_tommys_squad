import pytest

from ledger import money


@pytest.mark.parametrize("text, cents", [
    ("1.234,56", 123456), ("0,05", 5), ("-0,5", -50), ("12", 1200), ("1234,5", 123450),
])
def test_parse_de(text, cents):
    assert money.parse_de(text) == cents


@pytest.mark.parametrize("text", ["", "1,234", "abc", "1.23,45", None])
def test_parse_de_refuses_what_is_no_amount(text):
    with pytest.raises(ValueError):
        money.parse_de(text)


def test_format_de_and_eur():
    assert money.format_de(123456) == "1.234,56"
    assert money.format_de(-5) == "-0,05"
    assert money.format_de(0) == "0,00"
    assert money.format_de(-123456789) == "-1.234.567,89"
    assert money.format_eur(2735) == "27,35 €"


def test_format_refuses_what_is_not_cents():
    for value in (1.5, "12", True):
        with pytest.raises(ValueError):
            money.format_de(value)


def test_percent_of_rounds_half_up():
    assert money.percent_of(150, 19) == 29
    assert money.percent_of(1000, 7) == 70
    assert money.percent_of(1, 19) == 0
    assert money.percent_of(0, 19) == 0


def test_percent_of_refuses_a_bad_percent():
    for percent in (-1, 101, 19.0, True):
        with pytest.raises(ValueError):
            money.percent_of(100, percent)


def test_allocate_splits_and_keeps_the_sum():
    assert money.allocate(100, 3) == [34, 33, 33]
    assert money.allocate(5, 5) == [1, 1, 1, 1, 1]
    assert money.allocate(7, 1) == [7]
    with pytest.raises(ValueError):
        money.allocate(100, 0)
