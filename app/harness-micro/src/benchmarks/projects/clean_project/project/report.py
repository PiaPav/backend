from duration import format_duration
from totals import total_minutes


def render_timesheet(entries: list[int]) -> str:
    return f"Time recorded: {format_duration(total_minutes(entries))}"
