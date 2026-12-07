"""Close window shared by the billing workpapers."""
from datetime import date, datetime, time, timedelta, timezone
from os import environ

DEMO_MONTH = '2026-10'


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


START = date.fromisoformat(environ.get('BILLING_RECON_MONTH', DEMO_MONTH) + '-01')
END = next_month(START)
FOLLOWING_END = next_month(END)
OPENING_DATE = START - timedelta(days=1)
OCT, NOV, SEP = (value.isoformat()[:7] for value in (START, END, OPENING_DATE))
CURRENT_LABEL, NEXT_LABEL = (value.strftime('%b %Y') for value in (START, END))
CURRENT_MONTH, NEXT_MONTH, PRIOR_MONTH = (value.strftime('%B') for value in (START, END, OPENING_DATE))
CUTOFF = (datetime.fromisoformat('2026-11-11T18:00:00-07:00') if OCT == DEMO_MONTH else
          datetime.combine(FOLLOWING_END, time.min, timezone.utc) - timedelta(microseconds=1))
