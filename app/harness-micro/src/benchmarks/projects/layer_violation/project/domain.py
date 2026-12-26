def display_total(cents: int) -> str:
    units, remainder = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{sign}{units}.{remainder:02d}"
