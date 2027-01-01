"""Port of src/lib/agent-context/__tests__/ledger-context.test.ts. The statistics are given, as the TS gave the RPC's answer (their
own tests are tests/reports/test_ledger_usage_stats_pg.py); the rules, templates, settings and counts are real rows."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest
import pytest_asyncio
from api.agent import ledger_context as ledger_stats
from api.agent.context import ledger_context
from api.agent.context.ledger_context import build_ledger_context, build_ledger_digest, read_written_rules
from api.common.js_json import js_stringify, json_parse
from api.settings import settings
from api.tests.agent.conftest import Calls, insert_row, second_company
from api.tests.fixtures.payroll import insert_salary_run
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 7, 7, 10, tzinfo=UTC)
EMPTY: dict[str, Any] = {
  "account_usage": [],
  "counterparty_patterns": [],
  "supplier_patterns": [],
  "vat_treatments_used": [],
  "median_booking_lag_days": None,
}


def failure(message: str) -> OperationalError:
  return OperationalError("SELECT", {}, Exception(message))


@pytest_asyncio.fixture(autouse=True)
async def company(tenant: Seeded) -> Seeded:
  return tenant


@pytest.fixture(autouse=True)
def stats(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """get_ledger_usage_stats answering empty statistics; a test sets its own."""
  fake = Calls(EMPTY)
  monkeypatch.setattr(ledger_stats, "get_ledger_usage_stats", fake)
  return fake


@pytest.fixture
def given(stats: Calls) -> Callable[..., None]:
  def give(**sections: Any) -> None:
    stats.result = {**EMPTY, **sections}

  return give


async def add_rule(session: AsyncSession, company: Seeded, rule_name: str, priority: int, **values: Any) -> None:
  row = {"rule_type": "merchant_name", "debit_account": "4010", "source": "user_description", **values}
  await insert_row(session, "mapping_rules", **{"company_id": company.company_id, "rule_name": rule_name, "priority": priority, **row})


async def add_template(session: AsyncSession, company: Seeded, name: str, **values: Any) -> None:
  row = {"debit_account": "4010", "credit_account": "1930", **values}
  await insert_row(session, "categorization_templates", **{"company_id": company.company_id, "counterparty_name": name, **row})


def bank(counterparty: str, key: str, occurrences: int, category: str | None, agree: int, account: str | None) -> dict[str, Any]:
  return {
    "counterparty": counterparty,
    "counterparty_key": key,
    "occurrences": occurrences,
    "last_booked": "2026-07-01",
    "dominant_category": category,
    "dominant_category_count": agree,
    "dominant_account_number": account,
  }


def imported(**over: Any) -> dict[str, Any]:
  return {
    "counterparty": "Telia Sverige AB",
    "counterparty_key": "telia sverige",
    "vouchers": 12,
    "last_booked": "2026-06-28",
    "settled_via": "payable",
    "dominant_account_number": "6212",
    "dominant_account_count": 12,
    "vat_treatment": "standard_25",
    "vat_treatment_count": 12,
    **over,
  }


KLARNA = bank("KLARNA AB", "klarna", 10, "expense_bank_fees", 9, "6570")


def size(value: Any) -> int:
  return len(js_stringify(value).encode())


class TestTheWindow:
  async def test_reaches_twelve_months_back_from_now_and_counts_the_posted_entries_in_it(self, session: AsyncSession, company: Seeded) -> None:
    await insert_posted_journal_entry(session, company, entry_date=date(2026, 3, 1), voucher_number=1)
    await insert_draft_journal_entry(session, company, entry_date=date(2026, 3, 2))
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["meta"] == {
      "computed_at": "2026-07-07T10:00:00.000Z",
      "window": {"from": "2025-07-07", "to": "2026-07-07"},
      "coverage": {"posted_entries_window": 1},
    }
    # A year later the entry is out of the window.
    later = await build_ledger_context(session, company.company_id, NOW.replace(year=2027))
    assert later["meta"]["coverage"]["posted_entries_window"] == 0

  @pytest.mark.parametrize(
    ("instant", "start", "end"),
    [
      (datetime(2026, 7, 1, 23, 30, tzinfo=UTC), "2025-07-02", "2026-07-02"),
      (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), "2025-01-16", "2026-01-16"),
    ],
  )
  async def test_ends_on_the_day_it_is_in_stockholm(
    self, session: AsyncSession, company: Seeded, stats: Calls, instant: datetime, start: str, end: str
  ) -> None:
    ctx = await build_ledger_context(session, company.company_id, instant)
    assert ctx["meta"]["window"] == {"from": start, "to": end}
    assert stats.seen[0][0][1:] == (company.company_id, date.fromisoformat(start))


class TestPatterns:
  async def test_maps_account_usage_rows(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(account_usage=[{"account_number": "1930", "account_name": "Företagskonto", "postings": 890, "last_used": "2026-07-05"}])
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["account_usage"] == [{"account_number": "1930", "account_name": "Företagskonto", "postings_12m": 890, "last_used": "2026-07-05"}]

  async def test_excludes_counterparty_patterns_below_the_share_floor(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(counterparty_patterns=[KLARNA, bank("MIXED AB", "mixed", 10, "expense_other", 5, "4010"), bank("NOCAT AB", "nocat", 4, None, 0, "4010")])
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["counterparty_patterns"] == [
      {
        "counterparty": "KLARNA AB",
        "dominant": {"category": "expense_bank_fees", "account_number": "6570", "vat_treatment": None},
        "evidence": {"seen_12m": 10, "agree": 9, "share": 0.9, "last_booked": "2026-07-01"},
        "source": "history",
      }
    ]

  async def test_prefers_the_template_account_and_vat_treatment(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(counterparty_patterns=[KLARNA, bank("SL", "sl", 3, "expense_travel", 3, "5810")])
    await add_template(session, company, "klarna", debit_account="6580", vat_treatment="standard_25")
    await add_template(session, company, "sl", debit_account="9999", is_active=False)
    klarna, sl = (await build_ledger_context(session, company.company_id, NOW))["counterparty_patterns"]
    assert klarna["source"] == "template"
    assert klarna["dominant"] == {"category": "expense_bank_fees", "account_number": "6580", "vat_treatment": "standard_25"}
    assert (sl["source"], sl["dominant"]["account_number"]) == ("history", "5810")

  async def test_fills_from_imported_verifikat_after_the_bank_rows_with_their_basis(
    self, session: AsyncSession, company: Seeded, given: Callable[..., None]
  ) -> None:
    given(counterparty_patterns=[KLARNA], imported_counterparty_patterns=[imported()])
    first, second = (await build_ledger_context(session, company.company_id, NOW))["counterparty_patterns"]
    assert first["source"] == "history"
    assert second == {
      "counterparty": "Telia Sverige AB",
      "dominant": {"category": None, "account_number": "6212", "vat_treatment": "standard_25"},
      "evidence": {"seen_12m": 12, "agree": 12, "share": 1, "last_booked": "2026-06-28"},
      "source": "imported_vouchers",
      "settled_via": "payable",
    }

  async def test_needs_two_imported_verifikat_and_the_share_on_the_account(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(
      imported_counterparty_patterns=[
        imported(counterparty="Once AB", counterparty_key="once", vouchers=1, dominant_account_count=1, vat_treatment_count=1),
        imported(counterparty="Mixed AB", counterparty_key="mixed", vouchers=10, dominant_account_count=6, vat_treatment_count=6),
        imported(counterparty="No Account AB", counterparty_key="no account", dominant_account_number=None, dominant_account_count=0),
        imported(counterparty="Twice AB", counterparty_key="twice", vouchers=2, dominant_account_count=2, vat_treatment_count=2),
      ]
    )
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert [p["counterparty"] for p in ctx["counterparty_patterns"]] == ["Twice AB"]

  async def test_never_lets_imported_history_override_a_counterparty_already_categorized(
    self, session: AsyncSession, company: Seeded, given: Callable[..., None]
  ) -> None:
    given(
      counterparty_patterns=[
        # Categorized but mixed: no bank pattern, and the imported history must not stand in for it.
        bank("TELIA", "telia sverige", 10, "expense_telecom", 5, "6212"),
        # Linked but never categorized: the imported history fills in.
        bank("ANTHROPIC", "anthropic", 4, None, 0, None),
      ],
      imported_counterparty_patterns=[
        imported(),
        imported(
          counterparty="ANTHROPIC* CLAUDE SUB", counterparty_key="anthropic", settled_via="bank", dominant_account_number="6540", vat_treatment="reverse_charge"
        ),
      ],
    )
    [found] = (await build_ledger_context(session, company.company_id, NOW))["counterparty_patterns"]
    assert (found["counterparty"], found["source"], found["settled_via"]) == ("ANTHROPIC* CLAUDE SUB", "imported_vouchers", "bank")
    assert found["dominant"] == {"category": None, "account_number": "6540", "vat_treatment": "reverse_charge"}

  async def test_reports_the_imported_vat_treatment_only_above_the_floor_and_adds_it_to_the_profile(
    self, session: AsyncSession, company: Seeded, given: Callable[..., None]
  ) -> None:
    def ten(name: str, treatment: str, agree: int, vouchers: int = 10) -> dict[str, Any]:
      counts = {"vouchers": vouchers, "dominant_account_count": vouchers, "vat_treatment_count": agree}
      return imported(counterparty=name, counterparty_key=name.lower(), vat_treatment=treatment, **counts)

    given(
      vat_treatments_used=["standard_25"],
      imported_counterparty_patterns=[
        ten("Restaurang AB", "reduced_12", 9),
        ten("Blandad Moms AB", "reduced_6", 6),
        ten("Bygg AB", "reverse_charge_domestic", 4, vouchers=4),
      ],
    )
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert [(p["counterparty"], p["dominant"]["vat_treatment"]) for p in ctx["counterparty_patterns"]] == [
      ("Restaurang AB", "reduced_12"),
      ("Blandad Moms AB", None),
      ("Bygg AB", "reverse_charge_domestic"),
    ]
    assert ctx["vat_profile"]["treatments_used_12m"] == ["standard_25", "reduced_12", "reverse_charge_domestic"]

  async def test_keeps_the_fifteen_pattern_cap_across_both_bases(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(
      counterparty_patterns=[bank(f"BANK {i}", f"bank {i}", 20, "expense_other", 20, "4010") for i in range(10)],
      imported_counterparty_patterns=[imported(counterparty=f"Imported {i}", counterparty_key=f"imported {i}") for i in range(25)],
    )
    patterns = (await build_ledger_context(session, company.company_id, NOW))["counterparty_patterns"]
    assert [p["source"] for p in patterns] == ["history"] * 10 + ["imported_vouchers"] * 5

  async def test_reads_statistics_without_the_imported_section_as_none(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(vat_treatments_used=["standard_25"])
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["counterparty_patterns"] == []
    assert ctx["vat_profile"]["treatments_used_12m"] == ["standard_25"]

  async def test_digests_the_top_patterns_with_their_basis_and_vat(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(counterparty_patterns=[KLARNA], imported_counterparty_patterns=[imported()])
    await insert_posted_journal_entry(session, company, entry_date=date(2026, 3, 1), voucher_number=1)
    assert build_ledger_digest(await build_ledger_context(session, company.company_id, NOW)) == {
      "resource_uri": "Accounted://ledger/context",
      "window_from": "2025-07-07",
      "posted_entries_window": 1,
      "top_counterparty_patterns": [
        {
          "counterparty": "KLARNA AB",
          "dominant_category": "expense_bank_fees",
          "dominant_account_number": "6570",
          "vat_treatment": None,
          "source": "history",
          "evidence": {"seen_12m": 10, "agree": 9, "last_booked": "2026-07-01"},
        },
        {
          "counterparty": "Telia Sverige AB",
          "dominant_category": None,
          "dominant_account_number": "6212",
          "vat_treatment": "standard_25",
          "source": "imported_vouchers",
          "settled_via": "payable",
          "evidence": {"seen_12m": 12, "agree": 12, "last_booked": "2026-06-28"},
        },
      ],
      "top_supplier_patterns": [],
    }

  async def test_maps_supplier_patterns_with_the_same_evidence_and_floor(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    def supplier(name: str, invoices: int, account: str | None, agree: int) -> dict[str, Any]:
      return {
        "supplier": name,
        "invoices": invoices,
        "last_invoice": "2026-06-28",
        "vat_treatment": "standard_25",
        "dominant_account_number": account,
        "dominant_account_count": agree,
      }

    given(supplier_patterns=[supplier("Telia Sverige AB", 12, "6212", 12), supplier("Blandat AB", 10, "4010", 5), supplier("Inga Rader AB", 3, None, 0)])
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["supplier_patterns"] == [
      {
        "supplier": "Telia Sverige AB",
        "dominant": {"account_number": "6212", "vat_treatment": "standard_25"},
        "evidence": {"seen_12m": 12, "agree": 12, "share": 1, "last_booked": "2026-06-28"},
        "source": "supplier_invoices",
      }
    ]
    assert build_ledger_digest(ctx)["top_supplier_patterns"] == [
      {
        "supplier": "Telia Sverige AB",
        "dominant_account_number": "6212",
        "vat_treatment": "standard_25",
        "evidence": {"seen_12m": 12, "agree": 12, "last_booked": "2026-06-28"},
      }
    ]


class TestExplicitRules:
  async def rules(self, session: AsyncSession, company: Seeded) -> list[dict[str, Any]]:
    return (await build_ledger_context(session, company.company_id, NOW))["explicit_rules"]

  async def test_lists_mapping_rules_separately_skipping_matchless_ones(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "SL resor", 1, merchant_pattern="SL*", debit_account="5810", vat_treatment="standard_6")
    await add_rule(session, company, "broken", 2)
    assert await self.rules(session, company) == [
      {"rule_name": "SL resor", "match": "SL*", "account_number": "5810", "vat_treatment": "standard_6", "source": "mapping_rule"}
    ]

  async def test_leaves_out_a_rule_learned_from_a_generic_bank_text(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Learned: INSÄTTNING", 1, merchant_pattern="INSÄTTNING", debit_account="1930")
    await add_rule(session, company, "Learned: KORTKÖP ICA MAXI", 2, merchant_pattern="KORTKÖP ICA MAXI")
    assert [r["match"] for r in await self.rules(session, company)] == ["KORTKÖP ICA MAXI"]

  async def test_lists_a_rule_learned_on_money_in_by_the_account_it_books(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Learned: Shop payout", 1, merchant_pattern="Shop payout", debit_account="1930", credit_account="3001")
    await add_rule(session, company, "Learned: Telia", 2, merchant_pattern="Telia", debit_account="6212", credit_account="1930")
    assert [r["account_number"] for r in await self.rules(session, company)] == ["3001", "6212"]

  async def test_leaves_out_a_learned_rule_whose_counterparty_rule_is_switched_off(
    self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await add_rule(session, company, "Learned: Shop payout", 1, merchant_pattern="Shop payout", debit_account="1930", credit_account="3001", source="auto")
    await add_rule(session, company, "Learned: Telia", 2, merchant_pattern="Telia", debit_account="6212", credit_account="1930", source="auto")
    await add_rule(session, company, "Described: SL", 3, merchant_pattern="SL", debit_account="5810")
    await add_template(session, company, "shop payout", counterparty_aliases=["shop payout"], debit_account="1930", credit_account="3001", is_active=False)
    assert [r["rule_name"] for r in await self.rules(session, company)] == ["Learned: Telia", "Described: SL"]
    # A failed read of the switched-off rules lists them as stored.
    monkeypatch.setattr(ledger_context, "read_switched_off_rules_by_name", Calls(failure("read failed")))
    assert [r["rule_name"] for r in await self.rules(session, company)] == ["Learned: Shop payout", "Learned: Telia", "Described: SL"]

  async def test_reads_every_active_row_of_the_company_twenty_five_at_most(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Learned: Telia", 30, merchant_pattern="Telia", source="auto")
    await add_rule(session, company, "Avslutad", 1, merchant_pattern="Ica", is_active=False)
    other = Seeded(company.user_id, await second_company(session, company), company.fiscal_period_id)
    await add_rule(session, other, "Grannen", 1, merchant_pattern="Ica")
    assert [r["rule_name"] for r in await self.rules(session, company)] == ["Learned: Telia"]
    for i in range(25):
      await add_rule(session, company, f"broken {i}", i)
    assert await self.rules(session, company) == []

  async def test_leaves_the_learned_rows_out_of_the_read_for_a_company_that_does_not_read_them(
    self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", str(company.company_id))
    for i in range(25):
      await add_rule(session, company, f"Learned: {i}", i, merchant_pattern=f"Butik {chr(97 + i)}", source="auto")
    await add_rule(session, company, "Described: SL", 30, merchant_pattern="SL", debit_account="5810")
    assert [r["rule_name"] for r in await self.rules(session, company)] == ["Described: SL"]


class TestProfileAndConventions:
  async def test_derives_them_from_the_settings_the_statistics_and_the_series(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(vat_treatments_used=["standard_25"], median_booking_lag_days=2.5)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company.company_id})
    await insert_row(
      session,
      "company_settings",
      company_id=company.company_id,
      user_id=company.user_id,
      vat_registered=True,
      moms_period="quarterly",
      accounting_method="accrual",
    )
    for series in ("B", "A"):
      await insert_row(
        session, "voucher_sequences", company_id=company.company_id, user_id=company.user_id, fiscal_period_id=company.fiscal_period_id, voucher_series=series
      )
    await insert_salary_run(session, company.company_id, company.user_id)
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["vat_profile"] == {"registered": True, "moms_period": "quarterly", "treatments_used_12m": ["standard_25"]}
    assert ctx["conventions"] == {
      "accounting_method": "accrual",
      "voucher_series_in_use": ["A", "B"],
      "salary_run_active": True,
      # Math.round: a half goes up.
      "typical_booking_lag_days": 3,
    }

  async def test_a_company_without_settings(self, session: AsyncSession, company: Seeded) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company.company_id})
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert ctx["vat_profile"] == {"registered": False, "moms_period": None, "treatments_used_12m": []}
    assert ctx["conventions"] == {
      "accounting_method": None,
      "voucher_series_in_use": [],
      "salary_run_active": False,
      "typical_booking_lag_days": None,
    }


class TestFailedReads:
  async def test_raises_when_the_statistics_fail(self, session: AsyncSession, company: Seeded, stats: Calls) -> None:
    stats.result = failure("boom")
    with pytest.raises(RuntimeError, match=r"ledger usage stats failed: .*boom"):
      await build_ledger_context(session, company.company_id, NOW)

  async def test_raises_when_a_secondary_read_fails_instead_of_reporting_empty_data(
    self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(ledger_context, "_explicit_rules", Calls(failure("rls denied")))
    with pytest.raises(RuntimeError, match=r"ledger context read failed \(mapping_rules\): .*rls denied"):
      await build_ledger_context(session, company.company_id, NOW)


class TestThePayloadBudget:
  IMPORTED = [
    imported(
      counterparty=f"Importerad leverantör Aktiebolag långt namn {i}".ljust(60, "."),
      counterparty_key=f"importerad leverantör aktiebolag långt namn {i}",
      vouchers=80 - i,
      settled_via="receivable",
      dominant_account_number="3041",
      dominant_account_count=80 - i,
      vat_treatment="reverse_charge_domestic",
      vat_treatment_count=80 - i,
    )
    for i in range(25)
  ]

  async def test_stays_under_twelve_kilobytes_on_a_dense_company(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    name = "Leverantör Aktiebolag med långt namn nr {}"
    given(
      account_usage=[
        {"account_number": str(4000 + i), "account_name": f"Konto med ett ganska långt namn nummer {i}", "postings": 500 - i, "last_used": "2026-07-01"}
        for i in range(20)
      ],
      counterparty_patterns=[
        bank(name.format(i).ljust(60, "."), name.format(i).lower(), 100 - i, "expense_office_supplies", 100 - i, "4010") for i in range(25)
      ],
      supplier_patterns=[
        {
          "supplier": f"Leverantörsfaktura Aktiebolag med långt namn nr {i}",
          "invoices": 50 - i,
          "last_invoice": "2026-07-01",
          "vat_treatment": "standard_25",
          "dominant_account_number": "6212",
          "dominant_account_count": 50 - i,
        }
        for i in range(15)
      ],
      imported_counterparty_patterns=self.IMPORTED,
      vat_treatments_used=["standard_25", "standard_12", "standard_6", "reverse_charge_eu"],
      median_booking_lag_days=2,
    )
    for i in range(25):
      await add_rule(session, company, f"Regel med beskrivande namn nummer {i}", i, merchant_pattern=f"MÖNSTER-{i}*", vat_treatment="standard_25")
      await add_template(session, company, name.format(i).lower(), vat_treatment="standard_25", occurrence_count=10)
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert (len(ctx["counterparty_patterns"]), len(ctx["supplier_patterns"]), len(ctx["explicit_rules"])) == (15, 10, 15)
    assert size(ctx) < 12 * 1024
    assert size(build_ledger_digest(ctx)) < 2.5 * 1024

  async def test_stays_under_it_when_imported_verifikat_fill_every_slot(self, session: AsyncSession, company: Seeded, given: Callable[..., None]) -> None:
    given(imported_counterparty_patterns=self.IMPORTED)
    ctx = await build_ledger_context(session, company.company_id, NOW)
    assert [p["source"] for p in ctx["counterparty_patterns"]] == ["imported_vouchers"] * 15
    assert size(ctx) < 12 * 1024
    assert size(build_ledger_digest(ctx)) < 2.5 * 1024


class TestReadWrittenRules:
  async def learned(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Learned: Telia", 8, merchant_pattern="TELIA AB", debit_account="5010", source="auto")
    await add_rule(session, company, "Learned: Ica", 9, merchant_pattern="ICA AB", debit_account="5010", source="auto")

  async def written(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Described: Hyresvärden", 3, merchant_pattern="HYRESVÄRDEN AB", debit_account="5010", vat_treatment="exempt")
    await add_rule(session, company, "Described: Banken", 5, merchant_pattern="BANKEN AB", debit_account="6570")

  async def names(self, session: AsyncSession, company: Seeded) -> list[str]:
    return [rule["rule_name"] for rule in await read_written_rules(session, company.company_id)]

  @pytest.fixture(params=[False, True], ids=["outside_the_precedent_switch", "inside_the_precedent_switch"])
  def switch(self, request: pytest.FixtureRequest, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once for a company whose learned rows are read, and once for one where they are not."""
    monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", str(company.company_id) if request.param else "")

  @pytest.mark.usefixtures("switch")
  async def test_is_empty_for_a_company_with_only_learned_rows(self, session: AsyncSession, company: Seeded) -> None:
    await self.learned(session, company)
    assert await self.names(session, company) == []

  @pytest.mark.usefixtures("switch")
  async def test_holds_only_the_written_rules_of_a_company_with_both(self, session: AsyncSession, company: Seeded) -> None:
    await self.learned(session, company)
    await self.written(session, company)
    assert await self.names(session, company) == ["Described: Hyresvärden", "Described: Banken"]

  @pytest.mark.usefixtures("switch")
  async def test_holds_every_written_rule_of_a_company_with_no_learned_rows(self, session: AsyncSession, company: Seeded) -> None:
    await self.written(session, company)
    assert await self.names(session, company) == ["Described: Hyresvärden", "Described: Banken"]

  @pytest.mark.usefixtures("switch")
  async def test_leaves_out_another_companys_rules_and_a_rule_that_is_switched_off(self, session: AsyncSession, company: Seeded) -> None:
    await self.written(session, company)
    other = Seeded(company.user_id, await second_company(session, company), company.fiscal_period_id)
    await add_rule(session, other, "Described: Grannen", 1, merchant_pattern="GRANNEN AB")
    await add_rule(session, company, "Described: Avslutad", 2, merchant_pattern="AVSLUTAD AB", is_active=False)
    assert await self.names(session, company) == ["Described: Hyresvärden", "Described: Banken"]

  async def test_gives_each_rule_as_the_bookkeeping_profile_gives_it(self, session: AsyncSession, company: Seeded) -> None:
    await self.learned(session, company)
    await self.written(session, company)
    assert await read_written_rules(session, company.company_id) == [
      {
        "rule_name": "Described: Hyresvärden",
        "match": "HYRESVÄRDEN AB",
        "account_number": "5010",
        "vat_treatment": "exempt",
        "source": "mapping_rule",
      },
      {"rule_name": "Described: Banken", "match": "BANKEN AB", "account_number": "6570", "vat_treatment": None, "source": "mapping_rule"},
    ]

  async def test_leaves_the_profiles_own_list_as_it_was(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.learned(session, company)
    await self.written(session, company)

    async def in_profile() -> list[str]:
      return [rule["rule_name"] for rule in (await build_ledger_context(session, company.company_id, NOW))["explicit_rules"]]

    assert await in_profile() == ["Described: Hyresvärden", "Described: Banken", "Learned: Telia", "Learned: Ica"]
    monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", str(company.company_id))
    assert await in_profile() == ["Described: Hyresvärden", "Described: Banken"]
    assert await self.names(session, company) == await in_profile()

  async def test_reads_the_first_twenty_five_written_rows_past_any_learned_ones(self, session: AsyncSession, company: Seeded, stats: Calls) -> None:
    for i in range(25):
      await add_rule(session, company, f"Learned: {i}", i, merchant_pattern=f"Butik {chr(97 + i)}", source="auto")
    await add_rule(session, company, "Described: SL", 30, merchant_pattern="SL")
    assert await self.names(session, company) == ["Described: SL"]
    for i in range(25):
      await add_rule(session, company, f"broken {i}", i)
    assert await self.names(session, company) == []
    # The rules alone: none of the ledger statistics around them.
    assert stats.seen == []

  async def test_leaves_out_a_rule_that_names_no_one_and_one_that_matches_nothing(self, session: AsyncSession, company: Seeded) -> None:
    await add_rule(session, company, "Described: SL", 1, merchant_pattern="SL*", debit_account="5810", vat_treatment="standard_6")
    await add_rule(session, company, "Described: avgift", 2, rule_type="description_pattern", description_pattern="MÅNADSAVGIFT", debit_account="6570")
    await add_rule(session, company, "Described: INSÄTTNING", 3, merchant_pattern="INSÄTTNING", debit_account="1930")
    await add_rule(session, company, "broken", 4)
    assert await read_written_rules(session, company.company_id) == [
      {"rule_name": "Described: SL", "match": "SL*", "account_number": "5810", "vat_treatment": "standard_6", "source": "mapping_rule"},
      {"rule_name": "Described: avgift", "match": "MÅNADSAVGIFT", "account_number": "6570", "vat_treatment": None, "source": "mapping_rule"},
    ]

  async def test_keeps_the_first_fifteen_as_the_profile_does(self, session: AsyncSession, company: Seeded) -> None:
    for i in range(20):
      await add_rule(session, company, f"Regel {i}", i, merchant_pattern=f"LEVERANTÖR {i} AB")
    assert await self.names(session, company) == [f"Regel {i}" for i in range(15)]

  async def test_raises_when_the_read_fails(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger_context, "_explicit_rules", Calls(failure("rls denied")))
    with pytest.raises(RuntimeError, match=r"written rules read failed: .*rls denied"):
      await read_written_rules(session, company.company_id)


async def test_the_real_statistics_feed_the_context(session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
  """Without the stand-in: the statistics' own shape serializes."""
  monkeypatch.undo()
  await insert_posted_journal_entry(session, company, entry_date=date(2026, 3, 1), voucher_number=1)
  ctx = await build_ledger_context(session, company.company_id, NOW)
  assert ctx["account_usage"]
  assert json_parse(js_stringify(ctx)) == ctx
