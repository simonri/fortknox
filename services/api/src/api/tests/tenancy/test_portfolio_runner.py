"""Port of src/lib/portfolio/__tests__/runner.test.ts (9 cases, all ported)."""

import asyncio

import pytest
from api.teams.runner import (
  FULL_MAX_CHARS,
  SUMMARY_MAX_CHARS,
  SUMMARY_ROW_LIMIT,
  RunnerCompany,
  RunnerError,
  run_across_companies,
  summarize_company_result,
)

COMPANIES = [RunnerCompany(c, f"{c.upper()} AB") for c in "abcdef"]


async def tick() -> None:
  await asyncio.sleep(0.005)


class Boom(Exception):
  code = "BOOM"


@pytest.mark.asyncio
class TestRunAcrossCompanies:
  async def test_runs_every_company_keeps_input_order_and_counts_outcomes(self) -> None:
    seen: list[str] = []

    async def invoke(company: RunnerCompany) -> dict[str, str]:
      seen.append(company.company_id)
      await tick()
      if company.company_id == "c":
        raise Boom("boom")
      return {"id": company.company_id.upper()}

    run = await run_across_companies(COMPANIES, invoke)
    assert [row.company.company_id for row in run.results] == ["a", "b", "c", "d", "e", "f"]
    assert run.succeeded == 5
    assert run.failed == 1
    assert run.skipped == []
    assert run.results[2].ok is False
    assert run.results[2].error == RunnerError(code="BOOM", message="boom")
    assert run.results[0].ok is True
    assert run.results[0].data == {"id": "A"}
    assert sorted(seen) == ["a", "b", "c", "d", "e", "f"]

  async def test_never_runs_more_than_the_pool_size_at_once_and_caps_the_pool_at_4(self) -> None:
    in_flight = 0
    peak = 0

    async def invoke(_company: RunnerCompany) -> None:
      nonlocal in_flight, peak
      in_flight += 1
      peak = max(peak, in_flight)
      await tick()
      in_flight -= 1

    await run_across_companies(COMPANIES, invoke, concurrency=2)
    assert peak == 2

    in_flight = 0
    peak = 0
    await run_across_companies(COMPANIES, invoke, concurrency=99)
    assert peak == 4

  async def test_reports_a_company_that_exceeds_its_own_budget_as_timeout_and_keeps_the_others(self) -> None:
    async def invoke(company: RunnerCompany) -> str:
      if company.company_id == "a":
        await asyncio.sleep(0.06)
        return "late"
      return "fast"

    run = await run_across_companies(COMPANIES[:2], invoke, per_company_timeout_ms=10)
    assert run.results[0].ok is False
    assert run.results[0].error is not None
    assert run.results[0].error.code == "TIMEOUT"
    assert run.results[0].error.message == "Company a did not answer within 10 ms"
    assert run.results[1].ok is True

  async def test_skips_companies_not_started_before_the_total_budget_runs_out(self) -> None:
    clock = 0

    async def invoke(_company: RunnerCompany) -> str:
      nonlocal clock
      clock += 100
      return "done"

    run = await run_across_companies(COMPANIES[:3], invoke, concurrency=1, total_timeout_ms=150, now=lambda: clock)
    # First company starts at t=0, second at t=100 (still inside), third at t=200 (outside): skipped, never invoked.
    assert [row.company.company_id for row in run.results] == ["a", "b"]
    assert [company.company_id for company in run.skipped] == ["c"]

  async def test_handles_an_empty_scope(self) -> None:
    async def invoke(_company: RunnerCompany) -> int:
      return 1

    run = await run_across_companies([], invoke)
    assert (run.results, run.skipped, run.succeeded, run.failed) == ([], [], 0, 0)


class TestSummarizeCompanyResult:
  def test_summary_mode_keeps_scalars_the_summary_object_and_the_first_rows_of_the_first_array(self) -> None:
    transactions = [{"id": i} for i in range(12)]
    value = {
      "period": {"from": "2026-01-01", "to": "2026-03-31"},
      "summary": {"total": 10},
      "transactions": transactions,
      "other": [1, 2, 3],
      "count": 12,
      "note": "x",
      "nested": {"deep": True},
      "next": {"tool": "x"},
    }
    result = summarize_company_result(value, "summary")
    assert result.truncated is False
    assert result.data == {
      "period": value["period"],
      "summary": {"total": 10},
      "transactions": transactions[:SUMMARY_ROW_LIMIT],
      "transactions_count": 12,
      "other_count": 3,
      "count": 12,
      "note": "x",
    }

  def test_full_mode_returns_the_value_unchanged_inside_the_budget(self) -> None:
    value = {"rows": [1, 2, 3], "nested": {"a": 1}}
    result = summarize_company_result(value, "full")
    assert (result.data, result.truncated) == (value, False)

  def test_trims_an_oversized_payload_and_flags_it(self) -> None:
    full = summarize_company_result({"text": "x" * (FULL_MAX_CHARS + 100)}, "full")
    assert full.truncated is True
    assert len(full.data["preview"]) == FULL_MAX_CHARS

    summary = summarize_company_result({"text": "y" * (SUMMARY_MAX_CHARS + 1)}, "summary")
    assert summary.truncated is True

  def test_passes_non_object_values_through(self) -> None:
    assert summarize_company_result("ok", "summary").data == "ok"
    assert summarize_company_result("ok", "summary").truncated is False
    assert summarize_company_result([1, 2], "summary").data == [1, 2]
    assert summarize_company_result([1, 2], "summary").truncated is False
