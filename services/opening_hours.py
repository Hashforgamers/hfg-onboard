"""Is a cafe open right now? Works on the hours the cafe list already sends."""
from datetime import timedelta

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def day_key(name):
    """'Tuesday', 'tues' and 'TUE' are all 'tue'."""
    return str(name or "").strip().lower()[:3]


def _minutes(value):
    try:
        hours, minutes = str(value).split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except ValueError:
        return None


def open_state(now, hours_for, open_days):
    """Hours can run past midnight, so last night's session may still be on.

    `hours_for(day)` gives (opens, closes) as "HH:MM:SS"; `open_days` holds the
    days the cafe opens at all, and an empty one means every day.
    """
    minute = now.hour * 60 + now.minute
    today, yesterday = DAYS[now.weekday()], DAYS[(now - timedelta(days=1)).weekday()]

    def works(day):
        return not open_days or day in open_days

    def window(day):
        opens, closes = (_minutes(v) for v in hours_for(day))
        if opens is None or closes is None:
            return None
        return opens, closes if closes > opens else closes + 24 * 60

    current, previous = window(today), window(yesterday)
    if current is None:
        return {"open_now": None, "closed_today": not works(today)}
    open_now = works(today) and current[0] <= minute < current[1]
    open_now = open_now or bool(previous and works(yesterday) and minute + 24 * 60 < previous[1])
    return {"open_now": open_now, "closed_today": not works(today)}
