"""Port of lib/bookkeeping/__tests__/counterparty-template-learned-dimensions.test.ts (9 cases).

Learned dimension bags that point at retired codes (dimensions D5): once a kostnadsställe or projekt is archived,
applying the learned bag turned the next booking into a DimensionValidationError, so learned bags are pruned to what
the registry accepts wherever templates are read for application.

Accounted's REGISTRY mock is real rows here (company_settings.dimensions_enabled, dimensions, dimension_values). The
registry check is ledger's validateEntryDimensions and its DimensionValidationError, both still stubs: while they are,
the check runs as `_validate_entry_dimensions` below (the TS body over the same tables) and raises a subclass of the
stub class that can be constructed, so the port's isinstance test sees the real class once ledger lands. The logger
mock is structlog's capture_logs.
"""

import inspect
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import counterparty_templates as ct
from api.bookkeeping.counterparty_templates import (
  build_mapping_result_from_counterparty_template,
  find_counterparty_templates_batch,
  load_counterparty_template_match,
  prune_learned_template_dimensions,
)
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.dimensions import service as dimensions
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class _DimensionValidationError(dimensions.DimensionValidationError):
  """dimension-errors.ts DimensionValidationError while ledger's class is a stub (its constructor raises PortStub)."""

  def __init__(self, issues: list[dict[str, Any]]) -> None:
    Exception.__init__(self, "Dimension validation failed")
    self.issues = issues


async def _validate_entry_dimensions(session: AsyncSession, company_id: Any, lines: list[Any]) -> None:
  """dimension-resolver.ts validateEntryDimensions."""
  union: dict[str, list[str]] = {}
  for line in lines:
    for dim_no, code in dimensions.normalize_line_dimensions(line).items():
      codes = union.setdefault(dim_no, [])
      if code not in codes:
        codes.append(code)
  if not union:
    return
  enabled = (await session.execute(text("SELECT dimensions_enabled FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar()
  if not enabled:
    return
  dim_rows = (
    (
      await session.execute(
        text("SELECT id, sie_dim_no, name, is_active FROM dimensions WHERE company_id = :c AND sie_dim_no IN :nos").bindparams(
          bindparam("nos", expanding=True)
        ),
        {"c": company_id, "nos": [int(n) for n in union]},
      )
    )
    .mappings()
    .all()
  )
  dim_id_by_no = {str(r["sie_dim_no"]): str(r["id"]) for r in dim_rows}
  archived = {str(r["sie_dim_no"]) for r in dim_rows if r["is_active"] is False}
  issues: list[dict[str, Any]] = []
  known: list[str] = []
  for dim_no, codes in union.items():
    dim_id = dim_id_by_no.get(dim_no)
    if not dim_id:
      issues.append({"sie_dim_no": dim_no, "code": None, "reason": "unknown_dimension"})
    elif dim_no in archived:
      issues.extend({"sie_dim_no": dim_no, "code": code, "reason": "archived_dimension"} for code in codes)
    else:
      known.append(dim_id)
  if known:
    value_rows = (
      (
        await session.execute(
          text("SELECT dimension_id, code, is_active FROM dimension_values WHERE company_id = :c AND CAST(dimension_id AS text) IN :ids").bindparams(
            bindparam("ids", expanding=True)
          ),
          {"c": company_id, "ids": known},
        )
      )
      .mappings()
      .all()
    )
    active = {(str(r["dimension_id"]), r["code"]): r["is_active"] for r in value_rows}
    for dim_no, codes in union.items():
      dim_id = dim_id_by_no.get(dim_no)
      if not dim_id or dim_no in archived:
        continue
      for code in codes:
        is_active = active.get((dim_id, code))
        if is_active is None:
          issues.append({"sie_dim_no": dim_no, "code": code, "reason": "unknown_value"})
        elif not is_active:
          issues.append({"sie_dim_no": dim_no, "code": code, "reason": "archived_value"})
  if issues:
    raise _DimensionValidationError(issues)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)
  # Async: it raises PortStub only when awaited, so it is replaced while its source is still the stub.
  if "raise PortStub(" in inspect.getsource(dimensions.validate_entry_dimensions):
    monkeypatch.setattr(dimensions, "validate_entry_dimensions", _validate_entry_dimensions)


async def _set_dimensions_enabled(session: AsyncSession, company_id: UUID, enabled: bool) -> None:
  await session.execute(
    text(
      "INSERT INTO company_settings (company_id, dimensions_enabled) VALUES (:c, :e) "
      + "ON CONFLICT (company_id) DO UPDATE SET dimensions_enabled = EXCLUDED.dimensions_enabled"
    ),
    {"c": company_id, "e": enabled},
  )


async def _registry(session: AsyncSession, company_id: UUID) -> None:
  """KS01 is active; P001 is archived; P002 is active; dimension 20 has no registry row at all."""
  await _set_dimensions_enabled(session, company_id, True)
  dim_1, dim_6 = uuid4(), uuid4()
  for dim_id, no, name in ((dim_1, 1, "Kostnadsställe"), (dim_6, 6, "Projekt")):
    await session.execute(
      text("INSERT INTO dimensions (id, company_id, sie_dim_no, name) VALUES (:id, :c, :no, :name)"), {"id": dim_id, "c": company_id, "no": no, "name": name}
    )
  for dim_id, code, active in ((dim_1, "KS01", True), (dim_6, "P001", False), (dim_6, "P002", True)):
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, :code, :code, :a)"),
      {"c": company_id, "d": dim_id, "code": code, "a": active},
    )


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await _registry(session, seeded.company_id)
  return seeded


def _warnings(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry.get("log_level") == "warning"]


class TestPruneLearnedTemplateDimensions:
  async def test_drops_an_archived_code_keeps_the_active_ones_and_says_so(self, session: AsyncSession, company: Seeded) -> None:
    template = make_categorization_template(id="tmpl-1", default_dimensions={"1": "KS01", "6": "P001"})
    with capture_logs() as logs:
      [pruned] = await prune_learned_template_dimensions(session, company.company_id, [template])
    assert pruned["default_dimensions"] == {"1": "KS01"}
    [warning] = _warnings(logs)
    assert warning["event"] == "learned dimension codes dropped: no longer active in the registry"
    assert warning["companyId"] == str(company.company_id)
    assert warning["templateId"] == "tmpl-1"
    assert warning["dropped"] == [{"sie_dim_no": "6", "code": "P001", "reason": "archived_value"}]

  async def test_prunes_line_pattern_bags_too(self, session: AsyncSession, company: Seeded) -> None:
    template = make_categorization_template(
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 0.5, "dimensions": {"6": "P001"}},
        {"account": "6110", "type": "business", "side": "debit", "ratio": 0.5, "dimensions": {"1": "KS01", "20": "KUND42"}},
      ]
    )
    with capture_logs() as logs:
      [pruned] = await prune_learned_template_dimensions(session, company.company_id, [template])
    assert pruned["line_pattern"] == [
      {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      {"account": "5410", "type": "business", "side": "debit", "ratio": 0.5},
      {"account": "6110", "type": "business", "side": "debit", "ratio": 0.5, "dimensions": {"1": "KS01"}},
    ]
    assert _warnings(logs)[0]["dropped"] == [
      {"sie_dim_no": "6", "code": "P001", "reason": "archived_value"},
      {"sie_dim_no": "20", "code": "KUND42", "reason": "unknown_dimension"},
    ]

  async def test_leaves_templates_whose_codes_are_all_active_untouched(self, session: AsyncSession, company: Seeded) -> None:
    template = make_categorization_template(default_dimensions={"1": "KS01", "6": "P002"})
    with capture_logs() as logs:
      result = await prune_learned_template_dimensions(session, company.company_id, [template])
    assert result[0] is template
    assert _warnings(logs) == []

  async def test_keeps_the_bags_verbatim_for_a_company_without_dimensions_enabled(self, session: AsyncSession, company: Seeded) -> None:
    await _set_dimensions_enabled(session, company.company_id, False)
    template = make_categorization_template(default_dimensions={"6": "P001"})
    result = await prune_learned_template_dimensions(session, company.company_id, [template])
    assert result[0] is template

  async def test_reads_nothing_when_no_template_carries_a_learned_bag(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_read(*args: Any, **kwargs: Any) -> None:
      raise AssertionError("no registry read expected")

    monkeypatch.setattr(dimensions, "validate_entry_dimensions", no_read)
    result = await prune_learned_template_dimensions(
      session, company.company_id, [make_categorization_template(), make_categorization_template(default_dimensions={})]
    )
    assert len(result) == 2

  async def test_fails_open_a_registry_lookup_that_throws_keeps_the_bags(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(dimensions, "validate_entry_dimensions", broken)
    template = make_categorization_template(default_dimensions={"6": "P001"})
    with capture_logs() as logs:
      result = await prune_learned_template_dimensions(session, company.company_id, [template])
    assert result[0] is template
    [warning] = _warnings(logs)
    assert warning["event"] == "learned dimension check failed, bags kept"
    assert warning["companyId"] == str(company.company_id)
    assert warning["error"] == "connection reset"


class TestReadsThatApplyLearnedBags:
  async def test_find_batch_match_carries_only_active_codes_and_so_does_the_booked_business_line(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(
      session,
      company.company_id,
      counterparty_name="telia",
      counterparty_aliases=["telia sverige ab"],
      debit_account="6200",
      credit_account="1930",
      default_dimensions={"1": "KS01", "6": "P001"},
    )
    tx = make_transaction(id="tx-1", merchant_name="Telia Sverige AB", amount=-1250)
    matches = await find_counterparty_templates_batch(session, company.company_id, [tx])
    match = matches["tx-1"]
    assert match.template["default_dimensions"] == {"1": "KS01"}
    lines = build_transaction_entry_lines(tx, build_mapping_result_from_counterparty_template(match, tx, "aktiebolag"))
    assert next(line for line in lines if line["account_number"] == "6200")["dimensions"] == {"1": "KS01"}

  async def test_load_match_none_for_an_id_that_is_not_an_active_template_of_the_company(self, session: AsyncSession, company: Seeded) -> None:
    assert await load_counterparty_template_match(session, company.company_id, "tmpl-x") is None
    assert await load_counterparty_template_match(session, company.company_id, str(uuid4())) is None

  async def test_load_match_the_picked_template_as_an_exact_match_learned_bags_pruned(self, session: AsyncSession, company: Seeded) -> None:
    template = await insert_template(session, company.company_id, confidence=ct.from_double(0.9), default_dimensions={"6": "P001"})
    match = await load_counterparty_template_match(session, company.company_id, template["id"])
    assert match is not None
    assert (match.match_method, match.confidence) == ("exact_alias", 0.9)
    assert match.template["default_dimensions"] == {}
    assert match.template["id"] == template["id"]
