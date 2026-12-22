"""reconciliation.api.05's unexplained checks against Node (record_reconciliation_unexplained.py): the receivables,
payables, bank and skattekonto checks run and explained over the scenarios of the TS suites (checks.test.ts,
refusals.test.ts) on the same company, here in the database. Every status, difference, side, sentence, refusal, part,
item, handle, note and next action is compared; the definitions are compared whole.

The reports the checks read are reports' stubs: they answer what Accounted's answered on the scenario
(unexplained_world.answer_reports)."""

from dataclasses import fields
from datetime import datetime
from typing import Any

import pytest
from api.reconciliation.unexplained.checks.bank_balance import BANK_BALANCE_VS_BANK
from api.reconciliation.unexplained.checks.reskontra import PAYABLES_VS_LEDGER, RECEIVABLES_VS_LEDGER
from api.reconciliation.unexplained.checks.skattekonto import SKATTEKONTO_VS_SKATTEVERKET
from api.reconciliation.unexplained.types import AnyCheckDefinition
from api.tests.parity.conftest import UNDEFINED, load_parity, parity_diff
from api.tests.reconciliation.unexplained_world import SCENARIOS, answer_reports, insert_world
from sqlalchemy.ext.asyncio import AsyncSession

CHECKS: list[AnyCheckDefinition] = [RECEIVABLES_VS_LEDGER, PAYABLES_VS_LEDGER, BANK_BALANCE_VS_BANK, SKATTEKONTO_VS_SKATTEVERKET]


def _comparable(result: dict[str, Any]) -> dict[str, Any]:
  """Without the source (each side's own object), its fetch time as an instant: PostgREST and the TS fixture write
  the same one differently."""
  out = {k: v for k, v in result.items() if k != "source"}
  if "balance_fetched_at" in out.get("facts", {}):
    out["facts"] = {**out["facts"], "balance_fetched_at": datetime.fromisoformat(out["facts"]["balance_fetched_at"]).isoformat()}
  return out


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_the_checks_answer_what_accounted_answers(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
  ctx = await insert_world(session, scenario)
  answer_reports(monkeypatch, scenario)

  for check in CHECKS:
    expected = SCENARIOS[scenario]["checks"][check.id]
    runs = await check.run(ctx)
    actual = [{"result": _comparable(dict(run)), "breakdown": await check.explain(ctx, run)} for run in runs]
    wanted = [{"result": _comparable(e["result"]), "breakdown": e["breakdown"]} for e in expected]
    assert parity_diff(actual, wanted, check.id, signed_zero=False) == []


def test_the_definitions_are_accounteds() -> None:
  recorded = load_parity("reconciliation/unexplained_definitions.expected.json.gz").cases[0].result
  own = [{f.name: getattr(check, f.name) for f in fields(check) if f.name not in ("run", "explain")} for check in CHECKS]
  assert UNDEFINED not in recorded
  assert parity_diff(own, recorded) == []
