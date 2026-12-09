import pytest

from ledger import money


@pytest.mark.parametrize("cents, percent, expected", [
    (-150, 19, -29), (-1250, 1, -13), (-50, 19, -10), (-1, 19, 0), (150, 19, 29),
    (-1005, 7, -70), (0, 19, 0),
])
def test_percent_of_rounds_half_away_from_zero(cents, percent, expected):
    assert money.percent_of(cents, percent) == expected


def test_percent_of_is_symmetric():
    for cents in range(-1000, 1001, 7):
        for percent in range(0, 101, 3):
            assert money.percent_of(-cents, percent) == -money.percent_of(cents, percent)


@pytest.mark.parametrize("cents, parts, expected", [
    (-100, 3, [-34, -33, -33]), (-5, 3, [-2, -2, -1]), (-2, 3, [-1, -1, 0]),
    (0, 3, [0, 0, 0]), (100, 3, [34, 33, 33]),
])
def test_allocate_mirrors_the_positive_split(cents, parts, expected):
    assert money.allocate(cents, parts) == expected


def test_allocate_keeps_the_sum_and_mirrors():
    for cents in range(-60, 61):
        for parts in range(1, 8):
            split = money.allocate(cents, parts)
            assert sum(split) == cents
            assert max(split) - min(split) <= 1
            assert split == [-x for x in money.allocate(-cents, parts)]
