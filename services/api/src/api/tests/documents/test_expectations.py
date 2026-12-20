"""Port of src/lib/inkorg/__tests__/expectations.test.ts (47): the pattern finding, the door, Väntas senare and På väg.

expectationsFrom asks resolvePortal for every pattern, and findPatterns for every bank series with no document:
purchasing's company-portals.ts, a PortStub until purchasing.api.08. The cases that reach it are needs_stub.
upcomingExpectations ranks names in the session (localeCompare 'sv'), so its cases take one.
"""

from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from api.common.dates import add_days_iso, add_months_iso
from api.documents.expectations import (
  DocumentEvidence,
  detect_cadence,
  document_evidence,
  evidence_document_ids,
  expectations_from,
  find_patterns,
  next_occurrence,
  purchases_on_the_way,
  upcoming_expectations,
)
from sqlalchemy.ext.asyncio import AsyncSession

NEEDS_PORTALS = pytest.mark.needs_stub("api.expenses.receipt_hunt.company_portals.resolve_portal (purchasing.api.08)")

TODAY = "2026-10-16"


def monthly(last_month: str, n: int, day: int = 4) -> list[str]:
  """`n` dates one month apart on `day`, the last one in `last_month` (YYYY-MM)."""
  last = f"{last_month}-{day:02d}"
  return [add_months_iso(last, i - n + 1) for i in range(n)]


_seq = count(1)


def tx(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"tx-{next(_seq)}",
    "date": "2026-10-04",
    "amount": Decimal(-699),
    "currency": "SEK",
    "amount_sek": None,
    "exchange_rate": None,
    "merchant_name": None,
    "description": "MOLNTJANSTEN",
    "document_id": None,
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"si-{next(_seq)}",
    "supplier_id": "sup-el",
    "invoice_date": "2026-10-01",
    "total": Decimal(1250),
    "total_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "document_id": None,
    **overrides,
  }


def history(**overrides: Any) -> dict[str, Any]:
  return {"transactions": [], "supplierInvoices": [], "suppliers": [{"id": "sup-el", "name": "Elbolaget Norr AB"}], "payments": [], **overrides}


def subscription_rows(dates: list[str], **overrides: Any) -> list[dict[str, Any]]:
  """A monthly bank subscription whose every row has its receipt (doc-<date>)."""
  return [tx(date=date, document_id=f"doc-{date}", **overrides) for date in dates]


def evidence_for(ids: list[str], door: Any, lag: int = 0) -> dict[str, DocumentEvidence]:
  """The same door for every document, arriving `lag` days after its date."""
  return {i: {"door": door, "arrived_on": add_days_iso(i.removeprefix("doc-"), lag)} for i in ids}


def expectations_of(h: dict[str, Any], evidence: dict[str, DocumentEvidence] | None = None) -> list[dict[str, Any]]:
  return expectations_from(find_patterns(h, TODAY), evidence or {})


class TestDetectCadence:
  def test_reads_a_year_of_bills_on_the_4th_as_monthly(self) -> None:
    fit = detect_cadence(monthly("2026-10", 12))
    assert fit is not None
    assert (fit["cadence"], fit["months"], fit["weak"]) == ("monthly", 1, False)
    assert fit["window_days"] >= 3

  def test_keeps_a_monthly_supplier_monthly_through_a_skipped_month(self) -> None:
    dates = [d for d in monthly("2026-10", 10) if d != "2026-08-04"]
    assert (detect_cadence(dates) or {}).get("cadence") == "monthly"

  def test_does_not_take_a_supplier_that_skips_every_other_month_for_monthly(self) -> None:
    assert detect_cadence(["2026-02-04", "2026-04-04", "2026-06-04", "2026-08-04", "2026-10-04"]) is None

  def test_reads_bills_that_move_with_weekends_as_monthly_with_a_window_that_covers_the_drift(self) -> None:
    fit = detect_cadence(["2026-04-06", "2026-05-04", "2026-06-04", "2026-07-03", "2026-08-04", "2026-09-07", "2026-10-05"])
    assert fit is not None
    assert fit["cadence"] == "monthly"
    assert 3 <= fit["window_days"] <= 7

  def test_tolerates_one_extra_purchase_in_a_year_of_monthly_bills(self) -> None:
    assert (detect_cadence([*monthly("2026-10", 12), "2026-06-20"]) or {}).get("cadence") == "monthly"

  def test_reads_four_bills_a_quarter_apart_as_quarterly(self) -> None:
    assert (detect_cadence(["2026-01-15", "2026-04-15", "2026-07-15", "2026-10-15"]) or {}).get("cadence") == "quarterly"

  def test_reads_two_bills_a_year_apart_as_a_weak_yearly_cadence(self) -> None:
    fit = detect_cadence(["2024-11-02", "2025-11-03"])
    assert fit is not None
    assert (fit["cadence"], fit["months"], fit["weak"]) == ("yearly", 12, True)

  def test_needs_enough_history_one_bill_or_two_a_month_apart_is_no_cadence(self) -> None:
    assert detect_cadence(["2026-10-04"]) is None
    assert detect_cadence(["2026-09-04", "2026-10-04"]) is None
    assert detect_cadence([]) is None

  def test_finds_no_cadence_in_purchases_at_random_intervals(self) -> None:
    assert detect_cadence(["2026-03-01", "2026-03-04", "2026-03-21", "2026-04-30", "2026-05-09", "2026-07-01"]) is None

  def test_counts_two_bills_on_one_day_once(self) -> None:
    assert (detect_cadence(["2026-08-04", "2026-08-04", "2026-09-04", "2026-10-04"]) or {}).get("cadence") == "monthly"


MONTHLY = {"months": 1, "days": 30.44}


class TestNextOccurrence:
  def test_is_one_month_after_the_latest_on_the_usual_day(self) -> None:
    assert next_occurrence(monthly("2026-10", 6), MONTHLY) == "2026-11-04"

  def test_does_not_let_one_late_bill_move_the_next_one(self) -> None:
    assert next_occurrence(["2026-06-04", "2026-07-04", "2026-08-04", "2026-09-04", "2026-10-06"], MONTHLY) == "2026-11-04"

  def test_skips_the_period_a_bill_already_came_early_for(self) -> None:
    # The October bill came on 30 September: the next one is November's.
    assert next_occurrence(["2026-06-04", "2026-07-04", "2026-08-04", "2026-09-03", "2026-09-30"], MONTHLY) == "2026-11-03"

  def test_keeps_a_turn_of_the_month_biller_at_the_turn_of_the_month(self) -> None:
    assert next_occurrence(["2026-06-30", "2026-07-31", "2026-09-01", "2026-09-30", "2026-10-31"], MONTHLY) == "2026-11-30"

  def test_steps_a_quarter_and_a_year(self) -> None:
    assert next_occurrence(["2026-04-15", "2026-07-15", "2026-10-15"], {"months": 3, "days": 91.31}) == "2027-01-15"
    assert next_occurrence(["2024-11-02", "2025-11-03"], {"months": 12, "days": 365.25}) == "2026-11-03"


class TestFindPatterns:
  def test_finds_a_monthly_bank_subscription_with_its_usual_amount_and_next_window(self) -> None:
    [pattern] = find_patterns(history(transactions=subscription_rows(monthly("2026-10", 8))), TODAY)
    assert {k: pattern[k] for k in ("key", "kind", "name", "bank_keys", "events", "last_seen", "amount")} == {
      "key": "bank:molntjansten",
      "kind": "bank",
      "name": "MOLNTJANSTEN",
      "bank_keys": ["molntjansten"],
      "events": 8,
      "last_seen": "2026-10-04",
      "amount": {"usual": 699, "min": 699, "max": 699},
    }
    assert pattern["fit"]["cadence"] == "monthly"
    assert pattern["next"]["expected"] == "2026-11-04"
    assert pattern["next"]["from"] < pattern["next"]["expected"] < pattern["next"]["to"]

  def test_follows_a_price_that_drifts_up(self) -> None:
    """The usual amount is the latest few, the range the latest six."""
    dates = monthly("2026-10", 12)
    rows = [tx(date=date, document_id=f"doc-{date}", amount=Decimal(-(100 + i * 5))) for i, date in enumerate(dates)]
    [pattern] = find_patterns(history(transactions=rows), TODAY)
    # Amounts run 100..155: the latest three are 145, 150, 155; the latest six 130..155.
    assert pattern["amount"] == {"usual": 150, "min": 130, "max": 155}

  def test_reads_foreign_charges_in_kronor_and_leaves_out_the_ones_without_a_kronor_amount(self) -> None:
    dates = monthly("2026-10", 4)
    rows = [
      tx(date=date, document_id=f"doc-{date}", currency="EUR", amount=Decimal(-20), amount_sek=None if i == 3 else -(Decimal("221.5") + i))
      for i, date in enumerate(dates)
    ]
    [pattern] = find_patterns(history(transactions=rows), TODAY)
    assert pattern["amount"] == {"usual": Decimal("222.5"), "min": Decimal("221.5"), "max": Decimal("223.5")}

  def test_drops_a_supplier_that_stopped_two_bills_in_a_row_did_not_come(self) -> None:
    assert find_patterns(history(transactions=subscription_rows(monthly("2026-07", 8))), TODAY) == []

  def test_keeps_a_supplier_whose_latest_bill_is_only_one_period_behind(self) -> None:
    [pattern] = find_patterns(history(transactions=subscription_rows(monthly("2026-09", 8))), TODAY)
    assert pattern["next"]["expected"] == "2026-10-04"

  def test_needs_enough_history(self) -> None:
    assert find_patterns(history(transactions=subscription_rows(monthly("2026-10", 2))), TODAY) == []

  @pytest.mark.xfail(
    strict=True,
    reason="api.expenses.receipt_hunt.select.can_have_email_receipt is at the old pin (no lone-utb or bare skatt words): select.ts delta, purchasing.delta.09",
  )
  def test_leaves_out_salary_and_tax_which_have_no_document_to_expect(self) -> None:
    rows = [
      *subscription_rows(monthly("2026-09", 8, 25), description="Löneutbetalning"),
      *subscription_rows(monthly("2026-10", 8, 12), description="Skattekonto inbetalning"),
    ]
    assert find_patterns(history(transactions=rows), TODAY) == []

  @NEEDS_PORTALS
  def test_leaves_out_a_bank_series_that_never_had_an_underlag_unless_the_portal_directory_knows_where_it_is(self) -> None:
    bare = [tx(date=date, description="MANADSAVGIFT KONTO") for date in monthly("2026-10", 6)]
    assert find_patterns(history(transactions=bare), TODAY) == []
    portal = [tx(date=date, description="HETZNER ONLINE GMBH") for date in monthly("2026-10", 6)]
    assert [p["key"] for p in find_patterns(history(transactions=portal), TODAY)] == ["bank:hetzner online"]

  @NEEDS_PORTALS
  def test_keeps_a_bank_series_that_never_had_an_underlag_when_the_company_added_a_portal_for_it(self) -> None:
    # A supplier the shared directory does not know, so only the company's portal keeps it.
    rows = [tx(date=date, description="ELLEVIO AB AUTOGIRO") for date in monthly("2026-10", 6)]
    assert find_patterns(history(transactions=rows), TODAY) == []
    ellevio = {"id": "p-ellevio", "counterparty_key": "ellevio", "vendor_name": "Ellevio", "url": "https://www.ellevio.se/foretag"}
    assert [p["key"] for p in find_patterns(history(transactions=rows), TODAY, [ellevio])] == ["bank:ellevio"]  # type: ignore[list-item]

  def test_reads_a_yearly_bill_from_two_years_and_only_when_the_two_amounts_agree(self) -> None:
    agree = [tx(date="2024-11-02", amount=Decimal(-1490), document_id="doc-a"), tx(date="2025-11-03", amount=Decimal(-1590), document_id="doc-b")]
    [pattern] = find_patterns(history(transactions=agree), TODAY)
    assert (pattern["fit"]["cadence"], pattern["fit"]["weak"], pattern["next"]["expected"]) == ("yearly", True, "2026-11-03")
    disagree = [tx(date="2024-11-02", amount=Decimal(-300), document_id="doc-a"), tx(date="2025-11-03", amount=Decimal(-4200), document_id="doc-b")]
    assert find_patterns(history(transactions=disagree), TODAY) == []

  def test_reads_a_supplier_from_its_registered_invoices_and_the_bank_rows_that_paid_them_name_it_at_the_bank(self) -> None:
    invoices = [invoice(invoice_date=date, document_id=f"doc-{date}") for date in monthly("2026-10", 6, 1)]
    paid = [tx(date=add_days_iso(inv["invoice_date"], 14), description="ELBOLAGET NORR", amount=Decimal(-1250)) for inv in invoices]
    pattern, *rest = find_patterns(
      history(
        supplierInvoices=invoices,
        transactions=paid,
        payments=[{"supplier_invoice_id": inv["id"], "transaction_id": p["id"]} for inv, p in zip(invoices, paid, strict=True)],
      ),
      TODAY,
    )
    # The paying rows belong to the supplier: no second, bank-keyed series for them.
    assert rest == []
    assert {k: pattern[k] for k in ("key", "kind", "name", "supplier_id", "bank_keys", "amount")} == {
      "key": "supplier:sup-el",
      "kind": "supplier",
      "name": "Elbolaget Norr AB",
      "supplier_id": "sup-el",
      "bank_keys": ["elbolaget norr"],
      "amount": {"usual": 1250, "min": 1250, "max": 1250},
    }
    assert pattern["next"]["expected"] == "2026-11-01"
    assert pattern["occurrences"][0]["paid_on"] == "2026-05-15"

  def test_names_a_bank_series_by_its_latest_row_whatever_order_the_rows_come_in(self) -> None:
    dates = list(reversed(monthly("2026-10", 4)))
    rows = [tx(date=date, document_id=f"doc-{date}", merchant_name="Molntjansten" if i == 0 else "MOLNTJANSTEN") for i, date in enumerate(dates)]
    assert find_patterns(history(transactions=rows), TODAY)[0]["name"] == "Molntjansten"


class TestDocumentEvidence:
  def test_takes_the_door_from_the_inbox_item_the_document_arrived_as_else_from_the_document_itself(self) -> None:
    evidence = document_evidence(
      [
        {"id": "d-peppol", "upload_source": "e_invoice", "file_name": "invoice.xml", "created_at": "2026-10-02T08:00:00Z"},
        {"id": "d-mail", "upload_source": "email", "file_name": "kvitto.pdf", "created_at": "2026-10-03T23:30:00Z"},
        {"id": "d-hand", "upload_source": "file_upload", "file_name": "scan.pdf", "created_at": "2026-10-05T10:00:00Z"},
        {"id": "d-ai", "upload_source": "api", "file_name": "faktura.pdf", "created_at": "2026-10-06T10:00:00Z"},
      ],
      [
        {"document_id": "d-peppol", "source": "peppol", "channel_context": {"channel": "peppol"}, "created_at": "2026-10-02T08:00:01Z"},
        {"document_id": "d-mail", "source": "email", "channel_context": None, "created_at": "2026-10-03T23:30:01Z"},
        {"document_id": "d-ai", "source": "upload", "channel_context": None, "created_at": "2026-10-06T10:00:01Z"},
      ],
    )
    assert evidence["d-peppol"] == {"door": "peppol", "arrived_on": "2026-10-02"}
    # 23:30 UTC is past midnight in Stockholm: it arrived on the 4th there.
    assert evidence["d-mail"] == {"door": "intake_email", "arrived_on": "2026-10-04"}
    assert evidence["d-hand"]["door"] == "upload"
    assert evidence["d-ai"]["door"] == "mcp"


DATES = monthly("2026-10", 6)
DOC_IDS = [f"doc-{d}" for d in DATES]


class TestExpectationsFrom:
  @NEEDS_PORTALS
  def test_names_the_door_most_of_the_latest_documents_came_through_and_how_long_they_take_after_the_bank_row(self) -> None:
    evidence = evidence_for(DOC_IDS, "intake_email", 1)
    evidence[DOC_IDS[0]] = {"door": "upload", "arrived_on": DATES[0]}
    [e] = expectations_of(history(transactions=subscription_rows(DATES)), evidence)
    assert e["door"] == "intake_email"
    # A day after the bank row, plus two days' grace.
    assert e["wait_days"] == 3
    assert e["portal"] is None

  @NEEDS_PORTALS
  def test_names_no_door_when_no_door_carries_most_of_them(self) -> None:
    evidence = {**evidence_for(DOC_IDS[:2], "intake_email"), **evidence_for(DOC_IDS[2:4], "whatsapp"), **evidence_for(DOC_IDS[4:], "upload")}
    [e] = expectations_of(history(transactions=subscription_rows(DATES)), evidence)
    assert e["door"] is None
    assert e["wait_days"] is None

  @NEEDS_PORTALS
  def test_needs_two_documents_through_a_door_before_it_is_the_usual_one(self) -> None:
    rows = [{**r, "document_id": None} if i < 5 else r for i, r in enumerate(subscription_rows(DATES))]
    [e] = expectations_of(history(transactions=rows), evidence_for([DOC_IDS[5]], "intake_email"))
    assert e["door"] is None

  @NEEDS_PORTALS
  def test_says_portal_for_a_supplier_the_portal_directory_knows_when_its_documents_are_uploaded_by_hand(self) -> None:
    rows = subscription_rows(DATES, description="HETZNER ONLINE GMBH")
    [e] = expectations_of(history(transactions=rows), evidence_for(DOC_IDS, "upload"))
    assert e["door"] == "portal"
    assert e["portal"] == {"vendor": "Hetzner", "url": "https://accounts.hetzner.com/invoice"}
    assert e["wait_days"] is None

  @NEEDS_PORTALS
  def test_says_portal_for_a_supplier_the_company_added_a_portal_for_the_companys_link_before_the_directorys(self) -> None:
    rows = subscription_rows(DATES, description="TELIA SVERIGE AB AUTOGIRO")
    telia: Any = {"id": "p-telia", "counterparty_key": "telia sverige", "vendor_name": "Telia", "url": "https://minasidor.telia.se/foretag"}
    [e] = expectations_from(find_patterns(history(transactions=rows), TODAY, [telia]), evidence_for(DOC_IDS, "upload"), [telia])
    assert e["door"] == "portal"
    assert e["portal"] == {"vendor": "Telia", "url": "https://minasidor.telia.se/foretag"}

    hetzner: Any = {"id": "p-h", "counterparty_key": "hetzner online", "vendor_name": "Hetzner", "url": "https://accounts.hetzner.com/invoice/list"}
    own = subscription_rows(DATES, description="HETZNER ONLINE GMBH")
    [h] = expectations_from(find_patterns(history(transactions=own), TODAY, [hetzner]), evidence_for(DOC_IDS, "upload"), [hetzner])
    assert h["portal"] == {"vendor": "Hetzner", "url": "https://accounts.hetzner.com/invoice/list"}

  @NEEDS_PORTALS
  def test_waits_the_default_five_days_for_a_door_that_delivers_by_itself_when_no_delay_was_ever_measured(self) -> None:
    invoices = [invoice(invoice_date=date, document_id=f"doc-{date}") for date in monthly("2026-10", 6, 1)]
    [e] = expectations_of(history(supplierInvoices=invoices), evidence_for([i["document_id"] for i in invoices], "peppol"))
    assert (e["door"], e["wait_days"], e["bank_keys"]) == ("peppol", 5, [])

  @NEEDS_PORTALS
  def test_does_not_wait_for_documents_that_usually_come_weeks_after_the_bank_row(self) -> None:
    """A person sends those on."""
    [e] = expectations_of(history(transactions=subscription_rows(DATES)), evidence_for(DOC_IDS, "intake_email", 30))
    assert e["door"] == "intake_email"
    assert e["wait_days"] is None

  def test_reads_only_the_latest_occurrences_documents(self) -> None:
    ids = evidence_document_ids(find_patterns(history(transactions=subscription_rows(monthly("2026-10", 12))), TODAY))
    assert len(ids) == 8
    assert "doc-2026-10-04" in ids
    assert "doc-2025-11-04" not in ids


@pytest.mark.asyncio
class TestUpcomingExpectations:
  @NEEDS_PORTALS
  async def test_lists_the_next_documents_due_within_45_days_soonest_first(self, session: AsyncSession) -> None:
    rows = [
      *subscription_rows(monthly("2026-10", 6, 4)),
      *subscription_rows(monthly("2026-10", 6, 12), description="KONTORSHOTELLET"),
      # Yearly, next due in a year: past the horizon.
      tx(date="2025-10-01", description="DOMANREGISTRET", amount=Decimal(-300), document_id="doc-y1"),
      tx(date="2026-09-30", description="DOMANREGISTRET", amount=Decimal(-300), document_id="doc-y2"),
    ]
    upcoming = await upcoming_expectations(session, expectations_of(history(transactions=rows)), TODAY)
    assert [(e["counterparty"], e["expected_on"]) for e in upcoming] == [("MOLNTJANSTEN", "2026-11-04"), ("KONTORSHOTELLET", "2026-11-12")]
    first = upcoming[0]
    assert (first["cadence"], first["occurrences"], first["last_seen"], first["amount"]["usual"]) == ("monthly", 6, "2026-10-04", 699)  # type: ignore[index]

  @NEEDS_PORTALS
  async def test_leaves_out_one_whose_window_has_passed_it_is_late_not_later(self, session: AsyncSession) -> None:
    expectations = expectations_of(history(transactions=subscription_rows(monthly("2026-09", 6))))
    assert len(expectations) == 1
    assert await upcoming_expectations(session, expectations, TODAY) == []

  @NEEDS_PORTALS
  async def test_keeps_one_whose_window_is_still_open(self, session: AsyncSession) -> None:
    expectations = expectations_of(history(transactions=subscription_rows(monthly("2026-09", 6, 14))))
    assert [e["expected_on"] for e in await upcoming_expectations(session, expectations, TODAY)] == ["2026-10-14"]

  @NEEDS_PORTALS
  async def test_lists_a_supplier_once_under_its_own_name_when_its_bank_text_also_bills_on_its_own(self, session: AsyncSession) -> None:
    invoices = [invoice(invoice_date=date) for date in monthly("2026-10", 6, 1)]
    paid = tx(date="2026-06-30", description="ELBOLAGET NORR", amount=Decimal(-1250))
    unlinked = subscription_rows(monthly("2026-10", 4, 2), description="ELBOLAGET NORR", amount=Decimal(-1250))
    expectations = expectations_of(
      history(supplierInvoices=invoices, transactions=[paid, *unlinked], payments=[{"supplier_invoice_id": invoices[0]["id"], "transaction_id": paid["id"]}])
    )
    assert sorted(e["key"] for e in expectations) == ["bank:elbolaget norr", "supplier:sup-el"]
    assert [e["key"] for e in await upcoming_expectations(session, expectations, TODAY)] == ["supplier:sup-el"]


OTW_DATES = monthly("2026-10", 6, 15)
OTW_DOC_IDS = [f"doc-{d}" for d in OTW_DATES]
# The October row is the open one: no receipt yet.
OTW_ROWS = [{**r, "id": "open-1", "document_id": None} if r["date"] == "2026-10-15" else r for r in subscription_rows(OTW_DATES)]
OPEN = [{"id": "open-1", "date": "2026-10-15", "merchant_name": None, "description": "MOLNTJANSTEN"}]


class TestPurchasesOnTheWay:
  @NEEDS_PORTALS
  def test_puts_a_purchase_on_its_way_while_its_receipt_is_due_through_the_intake_address(self) -> None:
    expectations = expectations_of(history(transactions=OTW_ROWS), evidence_for(OTW_DOC_IDS, "intake_email", 1))
    assert purchases_on_the_way(OPEN, expectations, TODAY) == [
      {"transaction_id": "open-1", "expectation_key": "bank:molntjansten", "counterparty": "MOLNTJANSTEN", "door": "intake_email", "expected_by": "2026-10-18"}
    ]

  @NEEDS_PORTALS
  def test_gives_it_back_to_the_person_once_its_receipt_is_overdue(self) -> None:
    expectations = expectations_of(history(transactions=OTW_ROWS), evidence_for(OTW_DOC_IDS, "intake_email", 1))
    assert purchases_on_the_way(OPEN, expectations, "2026-10-19") == []

  @NEEDS_PORTALS
  def test_never_puts_a_purchase_on_its_way_when_its_documents_are_uploaded_by_hand(self) -> None:
    expectations = expectations_of(history(transactions=OTW_ROWS), evidence_for(OTW_DOC_IDS, "upload"))
    assert purchases_on_the_way(OPEN, expectations, TODAY) == []

  @NEEDS_PORTALS
  def test_leaves_a_purchase_from_a_counterparty_with_no_cadence_to_the_person(self) -> None:
    lone = [{"id": "open-2", "date": "2026-10-15", "merchant_name": None, "description": "BYGGHANDELN"}]
    expectations = expectations_of(history(transactions=OTW_ROWS), evidence_for(OTW_DOC_IDS, "intake_email"))
    assert purchases_on_the_way(lone, expectations, TODAY) == []

  @NEEDS_PORTALS
  def test_finds_a_peppol_supplier_by_the_bank_text_its_earlier_payments_carried(self) -> None:
    # Invoices on the 28th, paid by autogiro 17 days later; September's has not come yet.
    invoices = [invoice(invoice_date=date, document_id=f"doc-{date}") for date in monthly("2026-08", 6, 28)]
    paid = [tx(date=add_days_iso(inv["invoice_date"], 17), description="Autogiro ELBOLAGET NORR", amount=Decimal(-1250)) for inv in invoices]
    expectations = expectations_of(
      history(
        supplierInvoices=invoices,
        transactions=paid,
        payments=[{"supplier_invoice_id": inv["id"], "transaction_id": p["id"]} for inv, p in zip(invoices, paid, strict=True)],
      ),
      evidence_for([i["document_id"] for i in invoices], "peppol"),
    )
    autogiro = [{"id": "open-3", "date": "2026-10-15", "merchant_name": None, "description": "Autogiro ELBOLAGET NORR"}]
    # The invoices came before their payments: on its way for the grace days only.
    [found] = purchases_on_the_way(autogiro, expectations, TODAY)
    assert (found["transaction_id"], found["expectation_key"], found["door"], found["expected_by"]) == ("open-3", "supplier:sup-el", "peppol", "2026-10-17")

  @NEEDS_PORTALS
  def test_finds_a_supplier_no_payment_was_ever_linked_to_by_every_word_of_its_name_in_the_bank_text(self) -> None:
    invoices = [invoice(invoice_date=date, document_id=f"doc-{date}") for date in monthly("2026-10", 6, 1)]
    expectations = expectations_of(history(supplierInvoices=invoices), evidence_for([i["document_id"] for i in invoices], "peppol"))
    named = [{"id": "open-4", "date": "2026-10-14", "merchant_name": "ELBOLAGET NORR KUNDSERVICE", "description": None}]
    other = [{"id": "open-5", "date": "2026-10-14", "merchant_name": "ELBOLAGET SYD", "description": None}]
    assert [p["transaction_id"] for p in purchases_on_the_way(named, expectations, TODAY)] == ["open-4"]
    assert purchases_on_the_way(other, expectations, TODAY) == []

  @NEEDS_PORTALS
  def test_ignores_a_purchase_dated_after_today(self) -> None:
    expectations = expectations_of(history(transactions=OTW_ROWS), evidence_for(OTW_DOC_IDS, "intake_email", 1))
    assert purchases_on_the_way([{**OPEN[0], "date": "2026-10-17"}], expectations, TODAY) == []
