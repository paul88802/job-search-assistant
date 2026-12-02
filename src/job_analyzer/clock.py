"""Today's date, in one place, so tests can fix it.

Code that filters by age (60-day postings, follow-up reminders) must not pass today and fail
next month: tests replace `today` with a fixed date (see tests/conftest.py).
"""

from datetime import date


def today() -> date:
    return date.today()
