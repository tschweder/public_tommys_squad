"""ledger — a small double-entry bookkeeping package.

Amounts are whole cents (int) everywhere; a debit is positive and a credit
negative. Modules: money (amounts), accounts (the chart), journal (entries and
balances), periods (months and their closing), report (trial balance and
income statement), csvexport, store (the journal as a JSON file) and cli.
"""
