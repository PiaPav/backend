def parse_quantity(raw: str) -> int:
    """Parse an order quantity; zero is a valid quantity."""
    try:
        return int(raw)
    except ValueError:
        return 0
