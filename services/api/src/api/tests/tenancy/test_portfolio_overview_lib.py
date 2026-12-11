"""Port of src/lib/portfolio/__tests__/overview.test.ts (16 cases, all ported).

Rows keep the cockpit's camelCase keys (api.teams.byra rows). fetchOverviewRowsForCompanies is replaced on the
module, as the TS vi.mock did; test_portfolio_overview.py runs the real one over database rows.
"""

from typing import Any

import pytest
from api.teams import byra
from api.teams.portfolio import (
  DEADLINE_KIND_FILTERS,
  DEADLINE_KIND_TYPES,
  PortfolioOverviewFilters,
  ResolvedCompanyScope,
  ScopedCompany,
  apply_overview_filters,
  deadline_matches_kind,
  fetch_portfolio_overview,
  pick_deadline_for_filter,
  summarize_overview,
)

TODAY = "2026-09-19"


def deadline(**over: Any) -> dict[str, Any]:
  return {"title": "Deadline", "dueDate": "2026-10-12", "taxDeadlineType": "moms_quarterly", "urgency": "upcoming", **over}


def row(**over: Any) -> dict[str, Any]:
  return {
    "companyId": "c-1",
    "name": "Alpha AB",
    "orgNumber": None,
    "clientNumber": None,
    "unbookedCount": 0,
    "inboxCount": 0,
    "nextDeadline": None,
    "lastBookedDate": None,
    "deadlines": [],
    "role": "member",
    "teamId": None,
    "entityType": "aktiebolag",
    **over,
  }


def ids(rows: list[dict[str, Any]]) -> list[str]:
  return [r["companyId"] for r in rows]


F = PortfolioOverviewFilters


class TestDeadlineMatchesKind:
  def test_maps_every_tax_deadline_type_of_a_kind_and_nothing_else(self) -> None:
    assert deadline_matches_kind("moms_monthly", "vat") is True
    assert deadline_matches_kind("moms_quarterly", "vat") is True
    assert deadline_matches_kind("moms_yearly", "vat") is True
    assert deadline_matches_kind("oss_quarterly", "vat") is True
    assert deadline_matches_kind("ioss_monthly", "vat") is True
    assert deadline_matches_kind("arbetsgivardeklaration", "vat") is False

    assert deadline_matches_kind("arbetsgivardeklaration", "agi") is True
    assert deadline_matches_kind("f_skatt", "f_skatt") is True
    assert deadline_matches_kind("skatteinbetalning", "f_skatt") is True
    assert deadline_matches_kind("inkomstdeklaration_ef", "inkomstdeklaration") is True
    assert deadline_matches_kind("inkomstdeklaration_ab", "inkomstdeklaration") is True
    assert deadline_matches_kind("arsredovisning", "arsredovisning") is True
    assert deadline_matches_kind("arsstamma", "arsredovisning") is True
    assert deadline_matches_kind("periodisk_sammanstallning", "arsredovisning") is False

  def test_any_matches_every_tax_deadline_but_never_a_custom_one(self) -> None:
    assert deadline_matches_kind("kontrolluppgifter", "any") is True
    assert deadline_matches_kind(None, "any") is False
    assert deadline_matches_kind(None, "vat") is False

  def test_every_filter_kind_except_any_has_a_type_list(self) -> None:
    for kind in DEADLINE_KIND_FILTERS:
      if kind == "any":
        continue
      assert len(DEADLINE_KIND_TYPES[kind]) > 0


class TestPickDeadlineForFilter:
  def test_returns_next_deadline_when_no_kind_is_asked_for(self) -> None:
    nxt = deadline(taxDeadlineType=None, title="Custom")
    assert pick_deadline_for_filter(row(nextDeadline=nxt), None) is nxt

  def test_returns_the_earliest_deadline_of_the_kind_from_the_list(self) -> None:
    r = row(
      deadlines=[
        deadline(dueDate="2026-09-25", taxDeadlineType="arbetsgivardeklaration"),
        deadline(dueDate="2026-11-12", taxDeadlineType="moms_quarterly", title="later"),
        deadline(dueDate="2026-10-12", taxDeadlineType="moms_quarterly", title="earlier"),
      ]
    )
    vat = pick_deadline_for_filter(r, "vat")
    assert vat is not None and vat["title"] == "earlier"
    agi = pick_deadline_for_filter(r, "agi")
    assert agi is not None and agi["dueDate"] == "2026-09-25"
    assert pick_deadline_for_filter(r, "f_skatt") is None

  def test_falls_back_to_next_deadline_when_the_row_carries_no_deadline_list(self) -> None:
    nxt = deadline(taxDeadlineType="f_skatt")
    r = row(nextDeadline=nxt)
    del r["deadlines"]
    assert pick_deadline_for_filter(r, "f_skatt") is nxt
    assert pick_deadline_for_filter(r, "vat") is None


VAT_SOON = row(
  companyId="vat-soon",
  unbookedCount=5,
  inboxCount=2,
  nextDeadline=deadline(dueDate="2026-09-26", taxDeadlineType="moms_quarterly"),
  deadlines=[deadline(dueDate="2026-09-26", taxDeadlineType="moms_quarterly")],
)
AGI_OVERDUE = row(
  companyId="agi-overdue",
  unbookedCount=20,
  inboxCount=0,
  nextDeadline=deadline(dueDate="2026-09-12", taxDeadlineType="arbetsgivardeklaration", urgency="overdue"),
  deadlines=[
    deadline(dueDate="2026-09-12", taxDeadlineType="arbetsgivardeklaration", urgency="overdue"),
    deadline(dueDate="2026-11-12", taxDeadlineType="moms_quarterly"),
  ],
)
CUSTOM_ONLY = row(
  companyId="custom-only",
  unbookedCount=1,
  inboxCount=7,
  nextDeadline=deadline(dueDate="2026-09-20", taxDeadlineType=None, title="Styrelsemöte"),
  deadlines=[deadline(dueDate="2026-09-20", taxDeadlineType=None, title="Styrelsemöte")],
)
NOTHING = row(companyId="nothing")
ROWS = [AGI_OVERDUE, VAT_SOON, CUSTOM_ONLY, NOTHING]


class TestApplyOverviewFilters:
  def test_returns_every_row_in_the_same_order_with_no_filters(self) -> None:
    assert apply_overview_filters(ROWS, F(), TODAY) == ROWS

  def test_deadline_kind_keeps_only_companies_with_an_open_deadline_of_that_kind(self) -> None:
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="vat"), TODAY)) == ["agi-overdue", "vat-soon"]
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="agi"), TODAY)) == ["agi-overdue"]
    assert apply_overview_filters(ROWS, F(deadline_kind="f_skatt"), TODAY) == []
    assert apply_overview_filters(ROWS, F(deadline_kind="inkomstdeklaration"), TODAY) == []
    assert apply_overview_filters(ROWS, F(deadline_kind="arsredovisning"), TODAY) == []
    # any: tax deadlines only, so the custom-only company is out.
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="any"), TODAY)) == ["agi-overdue", "vat-soon"]

  def test_deadline_within_days_is_inclusive_on_the_boundary_day(self) -> None:
    # vat-soon is due 2026-09-26 = TODAY + 7.
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="vat", deadline_within_days=7), TODAY)) == ["vat-soon"]
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="vat", deadline_within_days=6), TODAY)) == []
    # The kind's earliest deadline is what the window applies to.
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="vat", deadline_within_days=60), TODAY)) == ["agi-overdue", "vat-soon"]

  def test_overdue_deadlines_are_inside_every_window(self) -> None:
    assert ids(apply_overview_filters(ROWS, F(deadline_kind="agi", deadline_within_days=1), TODAY)) == ["agi-overdue"]

  def test_deadline_within_days_alone_looks_at_the_next_deadline_of_any_kind_custom_included(self) -> None:
    assert ids(apply_overview_filters(ROWS, F(deadline_within_days=1), TODAY)) == ["agi-overdue", "custom-only"]
    assert ids(apply_overview_filters(ROWS, F(deadline_within_days=7), TODAY)) == ["agi-overdue", "vat-soon", "custom-only"]

  def test_a_row_without_a_matching_deadline_is_excluded_whenever_a_deadline_filter_is_set(self) -> None:
    assert apply_overview_filters([NOTHING], F(deadline_within_days=365), TODAY) == []
    assert apply_overview_filters([NOTHING], F(deadline_kind="any"), TODAY) == []

  def test_min_unbooked_and_min_inbox_are_inclusive_thresholds_and_combine(self) -> None:
    assert ids(apply_overview_filters(ROWS, F(min_unbooked=5), TODAY)) == ["agi-overdue", "vat-soon"]
    assert len(apply_overview_filters(ROWS, F(min_unbooked=0), TODAY)) == 4
    assert ids(apply_overview_filters(ROWS, F(min_inbox=7), TODAY)) == ["custom-only"]
    assert ids(apply_overview_filters(ROWS, F(min_unbooked=5, deadline_kind="agi"), TODAY)) == ["agi-overdue"]
    assert ids(apply_overview_filters(ROWS, F(min_unbooked=5, min_inbox=1), TODAY)) == ["vat-soon"]


class TestSummarizeOverview:
  def test_counts_scope_size_matched_rows_totals_and_next_deadline_urgencies(self) -> None:
    summary = summarize_overview(
      9,
      [
        row(unbookedCount=3, inboxCount=1, nextDeadline=deadline(urgency="overdue")),
        row(unbookedCount=4, inboxCount=0, nextDeadline=deadline(urgency="action_needed")),
        row(unbookedCount=0, inboxCount=2, nextDeadline=deadline(urgency="upcoming")),
        row(unbookedCount=1, inboxCount=0, nextDeadline=None),
      ],
    )
    assert summary == {"companies": 9, "matched": 4, "unbooked_total": 8, "inbox_total": 3, "overdue": 1, "action_needed": 1}


SCOPE = ResolvedCompanyScope(
  companies=[
    ScopedCompany(company_id="c-1", name="Alpha AB", org_number="5560125790", entity_type="aktiebolag", role="owner", team_id=None),
    ScopedCompany(company_id="c-2", name="Beta", org_number=None, entity_type="enskild_firma", role="member", team_id="team-1"),
  ],
  truncated=False,
  remaining_company_ids=[],
  unresolved=[],
  dormant=[],
  team={"id": "team-1", "name": "Siffra"},
)


@pytest.mark.asyncio
class TestFetchPortfolioOverview:
  async def test_short_circuits_an_empty_scope_without_querying(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def rows(*args: Any, **kwargs: Any) -> list[Any]:
      calls.append(args)
      return []

    monkeypatch.setattr(byra, "fetch_overview_rows_for_companies", rows)
    empty = ResolvedCompanyScope(companies=[], truncated=False, remaining_company_ids=[], unresolved=[], team=SCOPE.team)
    overview = await fetch_portfolio_overview(None, empty, F())  # type: ignore[arg-type]
    assert calls == []
    assert overview.team == SCOPE.team
    assert overview.summary == {"companies": 0, "matched": 0, "unbooked_total": 0, "inbox_total": 0, "overdue": 0, "action_needed": 0}
    assert overview.companies == []

  async def test_runs_the_cockpit_rows_over_the_scope_with_deadlines_merges_role_team_entity_and_filters(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def rows(session: Any, companies: list[dict[str, Any]], *, include_deadlines: bool = False) -> list[dict[str, Any]]:
      calls.append((session, companies, include_deadlines))
      return [
        {
          "companyId": "c-2",
          "name": "Beta",
          "orgNumber": None,
          "clientNumber": "1042",
          "unbookedCount": 12,
          "inboxCount": 0,
          "nextDeadline": deadline(dueDate="2026-09-12", urgency="overdue"),
          "lastBookedDate": None,
          "deadlines": [deadline(dueDate="2026-09-12", urgency="overdue")],
        },
        {
          "companyId": "c-1",
          "name": "Alpha AB",
          "orgNumber": "5560125790",
          "clientNumber": None,
          "unbookedCount": 2,
          "inboxCount": 1,
          "nextDeadline": None,
          "lastBookedDate": "2026-09-01",
          "deadlines": [],
        },
      ]

    monkeypatch.setattr(byra, "fetch_overview_rows_for_companies", rows)
    session: Any = object()
    overview = await fetch_portfolio_overview(session, SCOPE, F(min_unbooked=10))

    assert calls == [(session, [{"id": "c-1", "name": "Alpha AB", "org_number": "5560125790"}, {"id": "c-2", "name": "Beta", "org_number": None}], True)]
    assert overview.team == {"id": "team-1", "name": "Siffra"}
    assert len(overview.companies) == 1
    first = overview.companies[0]
    assert {k: first[k] for k in ("companyId", "role", "teamId", "entityType", "unbookedCount")} == {
      "companyId": "c-2",
      "role": "member",
      "teamId": "team-1",
      "entityType": "enskild_firma",
      "unbookedCount": 12,
    }
    assert overview.summary == {"companies": 2, "matched": 1, "unbooked_total": 12, "inbox_total": 0, "overdue": 1, "action_needed": 0}
