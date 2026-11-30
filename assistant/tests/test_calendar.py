import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import calendar_alerts  # noqa: E402
import calendar_sync  # noqa: E402

try:
    import icalendar  # noqa: F401
    import recurring_ical_events  # noqa: F401

    HAVE_CALENDAR = True
except ImportError:
    HAVE_CALENDAR = False

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:event-1
DTSTART:20261201T090000Z
DTEND:20261201T100000Z
SUMMARY:Standup
LOCATION:Office
END:VEVENT
END:VCALENDAR
"""

RECURRING = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:daily-1
DTSTART:20261201T090000Z
DTEND:20261201T091500Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Daily check
END:VEVENT
END:VCALENDAR
"""


@unittest.skipUnless(HAVE_CALENDAR, "calendar dependencies not installed")
class CalendarTests(unittest.TestCase):
    def test_parse_event_and_timezone(self):
        start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        events = calendar_sync.parse_calendar(ICS, "Test", start, end)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["summary"], "Standup")
        self.assertEqual(events[0]["location"], "Office")
        self.assertTrue(events[0]["start"].endswith("+01:00"))

    def test_recurring_event_expands(self):
        start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
        events = calendar_sync.parse_calendar(RECURRING, "Test", start, end)
        self.assertEqual(len(events), 3)

    def test_alert_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old_state = calendar_alerts.STATE_DIR
            calendar_alerts.STATE_DIR = root
            self.addCleanup(setattr, calendar_alerts, "STATE_DIR", old_state)
            now = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)
            starts = (now + timedelta(minutes=10)).isoformat()
            (root / "calendar.json").write_text(
                '{"events":[{"uid":"e1","summary":"Dentist","start":"'
                + starts
                + '","all_day":false,"location":"Clinic"}]}',
                encoding="utf-8",
            )
            sent = []

            def notify(text, **kwargs):
                sent.append(text)
                return True

            first = calendar_alerts.run_once(now=now, notify_fn=notify)
            second = calendar_alerts.run_once(now=now, notify_fn=notify)
            self.assertEqual(first["sent"], 1)
            self.assertEqual(second["sent"], 0)
            self.assertIn("Dentist", sent[0])


if __name__ == "__main__":
    unittest.main()
