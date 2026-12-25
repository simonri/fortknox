"""Port of src/lib/calendar/__tests__/ics-generator.test.ts. The whole text is held against Accounted's byte for byte by
the tax/calendar_feed parity fixture."""

import re
from typing import Any

from api.tax.ics_generator import generate_calendar_feed

# crm#1284: a dangling "T" on a whole-day duration (TRIGGER:-P14DT, TRIGGER:-PT) is not a valid duration.
DANGLING_T = re.compile(r"(?m)^(TRIGGER|DURATION):[+-]?P(\d+W)?(\d+D)?T\r?$")


def deadline(**over: Any) -> dict[str, Any]:
  row = {"id": "deadline-1", "title": "Test Deadline", "due_date": "2024-07-15", "due_time": None, "deadline_type": "other", "source": "user"}
  return {**row, "is_completed": False, "status": "upcoming", "reminder_offsets": None, **over}


SYSTEM = deadline(id="sys-1", title="Momsdeklaration Q4 2026", deadline_type="tax", source="system", due_date="2027-02-12")
USER = deadline(id="usr-1", title="Möte med revisorn", source="user", due_date="2027-02-01")


def feed(deadlines: list[dict[str, Any]], invoices: list[dict[str, Any]] | None = None, *, tax: bool = True, with_invoices: bool = False) -> str:
  return generate_calendar_feed(deadlines, invoices or [], include_tax_deadlines=tax, include_invoices=with_invoices)


class TestDeadlineFiltering:
  def test_includes_system_and_user_deadlines_when_tax_deadlines_are_on(self) -> None:
    ics = feed([SYSTEM, USER])
    assert "Momsdeklaration Q4 2026" in ics
    assert "Möte med revisorn" in ics

  def test_keeps_user_created_deadlines_when_tax_deadlines_are_off(self) -> None:
    ics = feed([SYSTEM, USER], tax=False)
    assert "Momsdeklaration Q4 2026" not in ics
    assert "Möte med revisorn" in ics


class TestAlarmAndDurationSyntax:
  """RFC 5545 3.3.6."""

  def test_writes_whole_day_reminder_offsets_as_valid_triggers(self) -> None:
    ics = feed([{**SYSTEM, "reminder_offsets": [14, 7, 1, 0]}])
    for trigger in ("TRIGGER:-P14D\r\n", "TRIGGER:-P7D\r\n", "TRIGGER:-P1D\r\n", "TRIGGER:PT0S\r\n"):
      assert trigger in ics
    assert not DANGLING_T.search(ics)

  def test_keeps_the_default_reminders_and_the_one_hour_event_duration_valid(self) -> None:
    ics = feed([USER])
    for line in ("TRIGGER:-P7D\r\n", "TRIGGER:-P1D\r\n", "DURATION:PT1H\r\n"):
      assert line in ics
    assert not DANGLING_T.search(ics)

  def test_writes_the_all_day_invoice_event_as_a_one_day_duration(self) -> None:
    invoice = {"id": "inv-1", "invoice_number": "1001", "due_date": "2027-03-12", "total": 1250, "currency": "SEK", "status": "sent"}
    ics = feed([], [{**invoice, "customer": {"name": "Kund AB"}}], with_invoices=True)
    for line in ("DTSTART;VALUE=DATE:20270312", "DURATION:P1D\r\n", "TRIGGER:-P3D\r\n"):
      assert line in ics
    assert not DANGLING_T.search(ics)

  def test_writes_deadline_times_as_swedish_wall_clock_times_in_utc(self) -> None:
    ics = feed([deadline(id="w", due_date="2027-02-12"), deadline(id="s", due_date="2027-06-30"), deadline(id="t", due_date="2027-02-15", due_time="14:30:00")])
    for start in ("DTSTART:20270212T080000Z", "DTSTART:20270630T070000Z", "DTSTART:20270215T133000Z"):
      assert start in ics
