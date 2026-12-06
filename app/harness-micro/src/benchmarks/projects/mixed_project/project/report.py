from catalog import unique_codes
from labels import format_label


def render_inventory(quantities: dict[str, int], codes: list[str]) -> str:
    return "\n".join(format_label(code, quantities[code]) for code in unique_codes(codes))
