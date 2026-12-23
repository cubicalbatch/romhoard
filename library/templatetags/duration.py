"""Template filter for job durations."""

from datetime import timedelta

from django import template

register = template.Library()


@register.filter
def format_duration(duration: timedelta | str | None) -> str:
    """Format a timedelta into short form string (e.g., "2m 15s", "1h 5m").

    Args:
        duration: Elapsed time. Negative values (clocks of two hosts differ)
            count as zero; text some jobs already formatted is kept as is.

    Returns:
        The two largest units, or "0s" when there is no duration.
    """
    if not duration:
        return "0s"
    if not isinstance(duration, timedelta):
        return str(duration)

    minutes, seconds = divmod(max(0, int(duration.total_seconds())), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if minutes:
        return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"
    return f"{seconds}s"
