def add_tag(tag: str, tags: list[str] = []) -> list[str]:
    """Add a tag to the supplied list, or start a new list if omitted."""
    tags.append(tag)
    return tags
