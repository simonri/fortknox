"""Ports of the /expense-claims route tests (purchasing.api.01):

- src/app/api/expense-claims/__tests__/route.test.ts: GET and POST /expense-claims
- src/app/api/expense-claims/[id]/__tests__/route.test.ts: DELETE /expense-claims/{id}
- src/app/api/expense-claims/payouts/__tests__/route.test.ts: GET and POST /expense-claims/payouts
- src/app/api/expense-claims/suggest-template/__tests__/route.test.ts: POST /expense-claims/suggest-template

The TS mocked the expense-claims service (registerExpenseClaim, deleteExpenseClaim, createPayoutBatch, the lists);
here the service and the create_expense_payout_batch RPC run for real (ported early by purchasing.api.01), so a mocked
service code is the state that produces it: another company's employee, no fiscal year, a claim already paid, a
refused insert. Two seams stay mocked as the TS mocked them: the register call where the case asserts what the route
hands the service (the dimension bags), and the payslip lookup (salary's findPayslipLineForClaim, an owner stub) for
ON_PAYSLIP. The AI service and the capability gate are mocked as in the TS."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.expenses import claim_endpoints, claims_service
from api.models.user import User
from api.salary import service as salary_service
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.ledger.conftest import anonymous, insert_period
from api.tests.purchasing.conftest import fetch_row, set_role
from api.tests.purchasing.test_mileage_routes import insert_employee
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_CLAIM = {
  "description": "USB-hubb",
  "expense_date": "2026-09-01",
  "amount": 500,
  "vat_amount": 100,
  "expense_account": "5410",
  "claimant_name": "Joakim Hansson",
}


async def bookable(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_period(session, company, user.id)
  await insert_accounts(session, company, user.id, "5410", "2641", "2893", "2820", "1930", "1935")


async def insert_claim(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  if columns.get("status") == "paid" and "payout_batch_id" not in columns:
    # A paid claim names the batch that paid it (expense_claims_check1).
    columns["payout_batch_id"] = uuid4()
    await session.execute(
      text("""
        INSERT INTO expense_payout_batches (id, company_id, user_id, claimant_name, payout_date, cash_account, liability_account, total_sek)
        VALUES (:id, :c, :u, 'Joakim Hansson', '2026-09-05', '1930', '2893', 500)
      """),
      {"id": columns["payout_batch_id"], "c": company, "u": user.id},
    )
  values: dict[str, Any] = {
    "id": uuid4(),
    "company_id": company,
    "user_id": user.id,
    "claimant_name": "Joakim Hansson",
    "description": "USB-hubb",
    "expense_date": date(2026, 9, 1),
    "amount_sek": Decimal(500),
    "vat_sek": Decimal(100),
    "currency": "SEK",
    "expense_account": "5410",
    "liability_account": "2893",
    "status": "registered",
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO expense_claims ({cols}) VALUES ({params})"), values)
  return values["id"]


# ── GET/POST /expense-claims ───────────────────────────────────────────────────────────────────────────────────────


async def test_get_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", "/expense-claims")).status_code == 401


async def test_get_lists_claims_and_passes_a_valid_status_filter(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  registered = await insert_claim(session, company, user)
  await insert_claim(session, company, user, status="paid")
  res = await client.get("/expense-claims", params={"status": "registered"})
  assert res.status_code == 200
  data = res.json()["data"]
  assert [c["id"] for c in data] == [str(registered)]
  assert data[0]["document"] is None and data[0]["batch"] is None


async def test_post_returns_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await set_role(session, company, user.id, "viewer")
  assert (await client.post("/expense-claims", json=VALID_CLAIM)).status_code == 403


async def test_post_registers_a_claim(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  res = await client.post("/expense-claims", json=VALID_CLAIM)
  assert res.status_code == 201
  data = res.json()["data"]
  claim = await fetch_row(session, "expense_claims", data["id"])
  assert claim is not None
  assert (claim["amount_sek"], claim["vat_sek"], claim["liability_account"], claim["status"]) == (Decimal("500.00"), Decimal("100.00"), "2893", "registered")
  assert str(claim["journal_entry_id"]) == data["journal_entry_id"]
  lines = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"),
      {"je": data["journal_entry_id"]},
    )
  ).all()
  assert [(a, float(d), float(c)) for a, d, c in lines] == [("5410", 400.0, 0.0), ("2641", 100.0, 0.0), ("2893", 0.0, 500.0)]


async def test_post_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", "/expense-claims", json=VALID_CLAIM)).status_code == 401


@pytest.fixture
def register_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """registerMock: what the route hands the service."""
  calls: list[Any] = []

  async def fake(session: Any, company_id: Any, user_id: Any, input_: Any) -> Any:
    calls.append((company_id, user_id, input_))
    return {"id": "claim-1"}

  monkeypatch.setattr(claims_service, "register_expense_claim", fake)
  return calls


async def test_post_hands_the_claim_level_and_per_line_dimension_bags_to_the_service(
  client: httpx.AsyncClient, company: UUID, user: User, register_calls: list[Any]
) -> None:
  lines = [
    {"account_number": "5410", "debit_amount": 400, "credit_amount": 0, "dimensions": {"1": "KS01"}},
    {"account_number": "2641", "debit_amount": 100, "credit_amount": 0},
    {"account_number": "2893", "debit_amount": 0, "credit_amount": 500},
  ]
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "dimensions": {"6": "P001"}, "lines": lines})
  assert res.status_code == 201
  (company_id, user_id, input_) = register_calls[0]
  assert (company_id, user_id) == (company, user.id)
  assert input_["dimensions"] == {"6": "P001"}
  assert input_["lines"][0]["account_number"] == "5410"
  assert input_["lines"][0]["dimensions"] == {"1": "KS01"}
  assert "dimensions" not in input_["lines"][1]
  assert "dimensions" not in input_["lines"][2]


@pytest.mark.parametrize(
  "extra",
  [
    {"dimensions": {"projekt": "P001"}},
    {
      "lines": [
        {"account_number": "5410", "debit_amount": 500, "credit_amount": 0, "dimensions": {"6": "{P1}"}},
        {"account_number": "2893", "debit_amount": 0, "credit_amount": 500},
      ]
    },
  ],
  ids=["on the claim", "on a line"],
)
async def test_post_rejects_a_malformed_dimensions_bag_with_a_400(
  client: httpx.AsyncClient, company: UUID, register_calls: list[Any], extra: dict[str, Any]
) -> None:
  assert (await client.post("/expense-claims", json={**VALID_CLAIM, **extra})).status_code == 400
  assert register_calls == []


async def test_post_rejects_vat_at_or_above_the_amount_with_a_field_level_400(client: httpx.AsyncClient, company: UUID, register_calls: list[Any]) -> None:
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "vat_amount": 500})
  assert res.status_code == 400
  assert any(e["field"] == "vat_amount" for e in res.json()["errors"])
  assert register_calls == []


async def test_post_hands_reverse_charge_to_the_service_for_a_receipt_from_abroad_without_vat(
  client: httpx.AsyncClient, company: UUID, user: User, register_calls: list[Any]
) -> None:
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "vat_amount": 0, "currency": "USD", "reverse_charge": "non_eu_services"})
  assert res.status_code == 201
  (company_id, user_id, input_) = register_calls[0]
  assert (company_id, user_id) == (company, user.id)
  assert (input_["reverse_charge"], input_["vat_amount"], input_["currency"]) == ("non_eu_services", 0, "USD")


@pytest.mark.parametrize(
  ("extra", "field"),
  [
    ({"vat_amount": 100}, "vat_amount"),
    (
      {
        "vat_amount": 0,
        "lines": [
          {"account_number": "5410", "debit_amount": 500, "credit_amount": 0},
          {"account_number": "2893", "debit_amount": 0, "credit_amount": 500},
        ],
      },
      "reverse_charge",
    ),
    ({"vat_amount": 0, "reverse_charge": "domestic_services"}, "reverse_charge"),
  ],
  ids=["with VAT on the receipt", "beside custom lines", "of a kind an utlägg does not book"],
)
async def test_post_rejects_reverse_charge_with_a_field_level_400(
  client: httpx.AsyncClient, company: UUID, register_calls: list[Any], extra: dict[str, Any], field: str
) -> None:
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "reverse_charge": "eu_services", **extra})
  assert res.status_code == 400
  assert field in [e["field"] for e in res.json()["errors"]]
  assert register_calls == []


async def test_post_rejects_a_claim_without_employee_or_claimant_name(client: httpx.AsyncClient, company: UUID) -> None:
  body = {k: v for k, v in VALID_CLAIM.items() if k != "claimant_name"}
  assert (await client.post("/expense-claims", json=body)).status_code == 400


async def test_post_maps_employee_not_found_to_404(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  other = await make_company(session, user, name="Other AB", active=False)
  stranger = await insert_employee(session, other, user)
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "employee_id": str(stranger)})
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "EMPLOYEE_NOT_FOUND"


async def test_post_maps_rate_unavailable_to_400(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await bookable(session, company, user)

  async def no_rate(*_args: Any) -> None:
    return None

  monkeypatch.setattr(claims_service, "fetch_exchange_rate", no_rate)
  res = await client.post("/expense-claims", json={**VALID_CLAIM, "currency": "EUR"})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_RATE_UNAVAILABLE"


async def test_post_maps_fiscal_period_not_found_to_400(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post("/expense-claims", json=VALID_CLAIM)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_NO_FISCAL_PERIOD"


async def test_post_maps_claim_insert_failed_to_500(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  async with refuse(session, "expense_claims", "INSERT"):
    res = await client.post("/expense-claims", json=VALID_CLAIM)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_SAVE_FAILED"


# ── DELETE /expense-claims/{id} ────────────────────────────────────────────────────────────────────────────────────


async def test_delete_returns_401_when_unauthenticated(app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
  claim = await insert_claim(session, company, user)
  assert (await anonymous(app, "DELETE", f"/expense-claims/{claim}")).status_code == 401
  assert await fetch_row(session, "expense_claims", claim) is not None


async def test_delete_maps_not_found_to_404(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.delete(f"/expense-claims/{uuid4()}")).status_code == 404


async def test_delete_answers_the_404_for_an_id_that_is_not_a_uuid(client: httpx.AsyncClient, company: UUID) -> None:
  # The route's uuidParams: answered before it reads.
  res = await client.delete("/expense-claims/missing")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_NOT_FOUND"


async def test_delete_maps_already_paid_and_on_payslip_to_409(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  paid = await insert_claim(session, company, user, status="paid")
  assert (await client.delete(f"/expense-claims/{paid}")).status_code == 409

  scheduled = await insert_claim(session, company, user)

  async def on_booked_run(*_args: Any) -> dict[str, Any]:
    return {"line_id": str(uuid4()), "salary_run_id": str(uuid4()), "run_status": "approved", "period_year": 2026, "period_month": 9}

  monkeypatch.setattr(salary_service, "find_payslip_line_for_claim", on_booked_run)
  res = await client.delete(f"/expense-claims/{scheduled}")
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_ON_PAYSLIP"


async def test_delete_maps_delete_failed_to_500(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  claim = await insert_claim(session, company, user)  # no verifikat: the row goes alone
  async with refuse(session, "expense_claims", "DELETE"):
    res = await client.delete(f"/expense-claims/{claim}")
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "EXPENSE_CLAIM_DELETE_FAILED"


async def test_delete_returns_the_reversal_entry_id_on_success(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  created = (await client.post("/expense-claims", json=VALID_CLAIM)).json()["data"]
  res = await client.delete(f"/expense-claims/{created['id']}")
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["id"], data["deleted"]) == (created["id"], True)
  storno = await fetch_row(session, "journal_entries", data["reversal_entry_id"])
  assert storno is not None
  assert str(storno["reverses_id"]) == created["journal_entry_id"]
  assert (await fetch_row(session, "journal_entries", created["journal_entry_id"]))["status"] == "reversed"  # type: ignore[index]
  assert await fetch_row(session, "expense_claims", created["id"]) is None


# ── GET/POST /expense-claims/payouts ───────────────────────────────────────────────────────────────────────────────


async def test_payout_returns_401_when_unauthenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", "/expense-claims/payouts", json={"claim_ids": [str(uuid4())], "payout_date": "2026-09-05", "cash_account": "1935"})
  assert res.status_code == 401


async def test_payout_creates_a_payout(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  claim = await insert_claim(session, company, user)
  res = await client.post("/expense-claims/payouts", json={"claim_ids": [str(claim)], "payout_date": "2026-09-05", "cash_account": "1935"})
  assert res.status_code == 201
  data = res.json()["data"]
  assert (data["ok"], data["total_sek"], data["claim_count"]) == (True, 500, 1)
  batch = await fetch_row(session, "expense_payout_batches", data["batch_id"])
  assert batch is not None and str(batch["journal_entry_id"]) == data["journal_entry_id"]
  paid = await fetch_row(session, "expense_claims", claim)
  assert paid is not None and (paid["status"], str(paid["payout_batch_id"])) == ("paid", data["batch_id"])
  entry = await fetch_row(session, "journal_entries", data["journal_entry_id"])
  assert entry is not None
  assert (entry["status"], entry["source_type"], entry["description"]) == ("posted", "expense_payout", "Utbetalning utlägg: Joakim Hansson (1 st)")
  lines = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"),
      {"je": data["journal_entry_id"]},
    )
  ).all()
  assert [(a, float(d), float(c)) for a, d, c in lines] == [("2893", 500.0, 0.0), ("1935", 0.0, 500.0)]


async def test_payout_rejects_a_non_19xx_cash_account(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  claim = await insert_claim(session, company, user)
  res = await client.post("/expense-claims/payouts", json={"claim_ids": [str(claim)], "payout_date": "2026-09-05", "cash_account": "2893"})
  assert res.status_code == 400
  assert (await fetch_row(session, "expense_claims", claim))["status"] == "registered"  # type: ignore[index]


async def _payout(client: httpx.AsyncClient, *claims: UUID) -> httpx.Response:
  return await client.post("/expense-claims/payouts", json={"claim_ids": [str(c) for c in claims], "payout_date": "2026-09-05", "cash_account": "1935"})


async def test_payout_maps_mixed_claimants_to_400(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  res = await _payout(client, await insert_claim(session, company, user), await insert_claim(session, company, user, claimant_name="Anna Berg"))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_MIXED_CLAIMANTS"


async def test_payout_maps_already_paid_to_409(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  res = await _payout(client, await insert_claim(session, company, user, status="paid"))
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_ALREADY_PAID"


async def test_payout_maps_claims_not_found_to_404(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  res = await _payout(client, uuid4())
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "EXPENSE_PAYOUT_CLAIMS_NOT_FOUND"


async def test_payout_maps_batch_insert_failed_to_500(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  claim = await insert_claim(session, company, user)
  async with refuse(session, "expense_payout_batches", "INSERT", errcode="XX000"):
    res = await _payout(client, claim)
  assert res.status_code == 500
  assert (await fetch_row(session, "expense_claims", claim))["status"] == "registered"  # type: ignore[index]


async def test_payouts_get_lists_payout_batches(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  await _payout(client, await insert_claim(session, company, user))
  res = await client.get("/expense-claims/payouts")
  assert res.status_code == 200
  assert len(res.json()["data"]) == 1


# ── POST /expense-claims/suggest-template ──────────────────────────────────────────────────────────────────────────

SUGGEST_BODY = {
  "description": "Supabase Pte. Ltd. subscription",
  "amount": 250,
  "candidates": [
    {"id": "static:software_saas", "name": "Programvara / SaaS", "hint": "Molntjänster"},
    {"id": "static:it_services", "name": "IT-tjänster"},
  ],
}


class _Ai:
  def __init__(self) -> None:
    self.configured = True
    self.answer: Any = {"template_ids": ["static:software_saas"]}
    self.requests: list[Any] = []
    self.capability: Any = None

  async def generate_structured(self, req: Any) -> Any:
    self.requests.append(req)
    if isinstance(self.answer, BaseException):
      raise self.answer
    return type("Result", (), {"value": self.answer})()


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> _Ai:
  fake = _Ai()
  monkeypatch.setattr(claim_endpoints, "get_ai_service", lambda: fake)
  monkeypatch.setattr(claim_endpoints, "get_ai_status", lambda: type("Status", (), {"configured": fake.configured})())

  async def capability(*_args: Any) -> Any:
    return fake.capability

  monkeypatch.setattr(claim_endpoints, "require_capability", capability)
  return fake


async def test_suggest_returns_401_when_unauthenticated(app: FastAPI, ai: _Ai) -> None:
  assert (await anonymous(app, "POST", "/expense-claims/suggest-template", json=SUGGEST_BODY)).status_code == 401
  assert ai.requests == []


async def test_suggest_returns_400_when_the_description_is_missing(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  assert (await client.post("/expense-claims/suggest-template", json={"candidates": SUGGEST_BODY["candidates"]})).status_code == 400


async def test_suggest_returns_400_when_candidates_are_empty(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  assert (await client.post("/expense-claims/suggest-template", json={"description": "Supabase", "candidates": []})).status_code == 400


async def test_suggest_returns_the_capability_response_when_the_ai_capability_is_blocked(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  ai.capability = JSONResponse({"error": "AI-funktioner ingår inte i din plan."}, status_code=402)
  res = await client.post("/expense-claims/suggest-template", json=SUGGEST_BODY)
  assert res.status_code == 402
  assert ai.requests == []


async def test_suggest_returns_empty_ids_without_calling_the_ai_when_it_is_unavailable(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  ai.configured = False
  res = await client.post("/expense-claims/suggest-template", json=SUGGEST_BODY)
  assert res.status_code == 200
  assert res.json()["data"]["template_ids"] == []
  assert ai.requests == []


async def test_suggest_returns_the_suggested_ids_filtered_to_known_candidates(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  ai.answer = {"template_ids": ["static:software_saas", "static:not-a-candidate"]}
  res = await client.post("/expense-claims/suggest-template", json=SUGGEST_BODY)
  assert res.status_code == 200
  assert res.json()["data"]["template_ids"] == ["static:software_saas"]
  assert ai.requests[0].tier == "extraction"
  assert "static:software_saas | Programvara / SaaS | Molntjänster\nstatic:it_services | IT-tjänster" in ai.requests[0].prompt
  assert "Amount (SEK-equivalent): 250\n" in ai.requests[0].prompt


async def test_suggest_degrades_to_empty_ids_when_the_ai_call_throws(client: httpx.AsyncClient, company: UUID, ai: _Ai) -> None:
  ai.answer = RuntimeError("model timeout")
  res = await client.post("/expense-claims/suggest-template", json=SUGGEST_BODY)
  assert res.status_code == 200
  assert res.json()["data"]["template_ids"] == []
