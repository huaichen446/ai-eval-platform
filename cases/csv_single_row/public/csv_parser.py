def parse_row(line: str) -> list[str]:
    """Split one CSV row into its fields."""
    return line.split(",")
