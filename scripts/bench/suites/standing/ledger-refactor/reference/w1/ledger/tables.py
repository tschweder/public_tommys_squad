"""tables — a text table: header, rule, rows, rule, footer."""
from __future__ import annotations


def render(header, rows, footer, align: str) -> str:
    """Every column as wide as its widest cell, two spaces between columns,
    "l" or "r" per column in ``align``, no spaces at the end of a line."""
    rows = [tuple(row) for row in rows]
    widths = [max(len(row[index]) for row in [tuple(header), *rows, tuple(footer)])
              for index in range(len(header))]

    def line(cells) -> str:
        return "  ".join(cell.ljust(width) if side == "l" else cell.rjust(width)
                         for cell, width, side in zip(cells, widths, align)).rstrip()

    rule = "  ".join("-" * width for width in widths)
    return "\n".join([line(header), rule, *(line(row) for row in rows), rule,
                      line(footer)]) + "\n"
