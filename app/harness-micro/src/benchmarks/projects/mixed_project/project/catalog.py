def unique_codes(codes: list[str]) -> list[str]:
    """Preserve first occurrence order."""
    seen = []
    for code in codes:
        if code not in seen:
            seen.append(code)
    return seen
