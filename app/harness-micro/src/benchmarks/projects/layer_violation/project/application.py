from domain import display_total


def receipt_line(cents: int) -> str:
    return f"Total: {display_total(cents)}"
