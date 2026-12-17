"""accounts — the chart of accounts."""
from __future__ import annotations

from dataclasses import dataclass

KINDS = ("asset", "liability", "equity", "income", "expense")

#: The account a period's result is booked to when it is closed.
EQUITY = "2000"


@dataclass(frozen=True)
class Account:
    code: str
    name: str
    kind: str

    def __post_init__(self):
        if not (isinstance(self.code, str) and self.code.isdigit() and len(self.code) == 4):
            raise ValueError(f"an account code is four digits, got {self.code!r}")
        if self.kind not in KINDS:
            raise ValueError(f"an account's kind is one of {', '.join(KINDS)}")


class Chart:
    """The accounts a journal may post to, by code."""

    def __init__(self, accounts=()):
        self._accounts: dict[str, Account] = {}
        for account in accounts:
            self.add(account)

    def add(self, account: Account) -> None:
        if account.code in self._accounts:
            raise ValueError(f"account {account.code} exists")
        self._accounts[account.code] = account

    def get(self, code: str) -> Account:
        try:
            return self._accounts[code]
        except KeyError:
            raise KeyError(f"no account {code}") from None

    def __contains__(self, code) -> bool:
        return code in self._accounts

    def __iter__(self):
        return iter(sorted(self._accounts.values(), key=lambda a: a.code))

    def of_kind(self, *kinds) -> list[Account]:
        return [account for account in self if account.kind in kinds]


def default_chart() -> Chart:
    return Chart([
        Account("1000", "Kasse", "asset"),
        Account("1200", "Bank", "asset"),
        Account("1400", "Forderungen", "asset"),
        Account("2000", "Eigenkapital", "equity"),
        Account("2970", "Gewinnvortrag", "equity"),
        Account("3300", "Verbindlichkeiten", "liability"),
        Account("4000", "Umsatzerlöse", "income"),
        Account("6000", "Wareneinsatz", "expense"),
        Account("6300", "Miete", "expense"),
    ])
