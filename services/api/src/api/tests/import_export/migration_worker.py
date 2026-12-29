"""The kit of the migration worker's tests: a job and its chunks in the real tables, moved by the real RPCs, whose calls are
recorded. Only the provider is replaced (the TS mocked the mappers, the RPCs and the tables too)."""

import itertools
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

import pytest
from api.migration_providers import customer_match, provider_client, provider_data_fetcher
from api.migration_providers import migration_job_rpc as rpc
from api.migration_providers import migration_job_worker as worker
from api.migration_providers.migration_payload import seal_migration_payload
from api.migration_providers.provider_data_fetcher import HydratedInvoices, HydratedParties
from api.models.user import User
from api.tests.import_export.arcim import Fakes, insert_consent, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

ACCOUNT = "5560000000"
_RPCS = (
  "claim_provider_migration_job",
  "save_provider_migration_page",
  "skip_provider_migration_resource",
  "commit_provider_migration_records",
  "commit_provider_migration_followup",
  "commit_provider_migration_source_rate_links",
  "advance_provider_migration_job",
  "release_provider_migration_job",
)


def sek(value: float, currency: str = "SEK") -> dict[str, Any]:
  return {"value": value, "currencyCode": currency}


def line(net: float = 100, **over: Any) -> dict[str, Any]:
  row = {"id": "1", "description": "Test", "quantity": 1, "unitCode": "st", "unitPrice": sek(net), "lineExtensionAmount": sek(net), "taxPercent": 25}
  return {**row, "accountNumber": "4010", **over}


def invoice_dto(source_id: str, *, net: float = 100, vat: float = 25, **over: Any) -> dict[str, Any]:
  """A SEK invoice of 125 kr with one row, customer and supplier alike."""
  return {
    "id": source_id,
    "invoiceNumber": source_id,
    "issueDate": "2026-01-01",
    "dueDate": "2026-01-31",
    "currencyCode": "SEK",
    "status": "sent",
    "customer": {"name": "Customer", "identifications": []},
    "supplier": {"name": "Supplier", "identifications": []},
    "lines": [line(net)],
    "taxTotal": {"taxAmount": sek(vat)},
    "legalMonetaryTotal": {"lineExtensionAmount": sek(net), "payableAmount": sek(net + vat)},
    "paymentStatus": {"paid": False, "balance": sek(net + vat)},
    "_raw": {"CustomerId": "customer", "SupplierId": "supplier"},
    **over,
  }


def customer_dto(source_id: str, **over: Any) -> dict[str, Any]:
  return {
    "id": source_id,
    "customerNumber": source_id,
    "active": True,
    "party": {"name": f"Customer {source_id}"},
    "_raw": {"CustomerNumber": source_id},
    **over,
  }


def supplier_dto(source_id: str, **over: Any) -> dict[str, Any]:
  return {
    "id": source_id,
    "supplierNumber": source_id,
    "active": True,
    "party": {"name": f"Supplier {source_id}"},
    "_raw": {"SupplierNumber": source_id},
    **over,
  }


class MigrationJob:
  """One provider migration job, run by the worker on its own session."""

  def __init__(self, session: AsyncSession, worker_session: AsyncSession, company_id: UUID, user: User, fakes: Fakes, patch: pytest.MonkeyPatch) -> None:
    self.session, self.worker_session, self.company_id, self.user, self.fakes = session, worker_session, company_id, user, fakes
    self.id = ""
    self.provider = "visma"
    self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    self.instead: dict[str, Callable[..., Awaitable[Any]]] = {}
    """An RPC's answer in place of the real one's."""
    self.real: dict[str, Callable[..., Awaitable[Any]]] = {}
    self.logs: list[Any] = []
    self.clock_ms = 0.0
    """How far the worker's clock runs ahead: a step that takes long, without waiting for it."""
    self._chunks = itertools.count(1)
    for name in _RPCS:
      self._record(patch, rpc, name)
    self._record(patch, customer_match, "adopt_provider_migration_invoice_party")
    patch.setattr(worker, "_now_ms", lambda: time.time() * 1000 + self.clock_ms)

  def _record(self, patch: pytest.MonkeyPatch, module: Any, name: str) -> None:
    real = self.real[name] = getattr(module, name)

    async def recorded(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
      self.calls.append((name, args, kwargs))
      return await self.instead.get(name, real)(session, *args, **kwargs)

    patch.setattr(module, name, recorded)

  async def start(self, provider: str = "visma", *resources: str, phase: str = "discover", **over: Any) -> None:
    self.provider = provider
    resources = resources or ("customers",)
    consent = await insert_consent(self.session, self.company_id, provider=provider, org_number="556000-0000")
    row = {"resources": list(resources), "phase": phase, "resource_index": 1 if phase == "discover" else len(resources) + 1, **over}
    if "fiscal_year_scope" in row:
      row["fiscal_year_scope"] = json.dumps(row["fiscal_year_scope"])
    job = await insert_row(
      self.session, "migration_jobs", company_id=self.company_id, user_id=self.user.id, consent_id=UUID(consent), provider=provider, account_key=ACCOUNT, **row
    )
    self.id = str(job)
    self.connect()

  def connect(self, org_number: str = "556000-0000", **over: Any) -> None:
    self.fakes.resolve_consent.answer = {"accessToken": "token", "consent": {"provider": self.provider, "org_number": org_number}, **over}

  async def chunk(self, resource: str, dto: Mapping[str, Any] | None = None, *, source_id: str | None = None, state: str = "pending", **over: Any) -> str:
    """A saved source record. Chunks are worked in the order they are added."""
    n = next(self._chunks)
    receipt = json.dumps(over.pop("receipt", {}))
    sealed = {"payload": "", "payload_hash": ""} if dto is None else seal_migration_payload(dto)
    row = {"id": UUID(int=(4 << 76) | (8 << 60) | n), "job_id": UUID(self.id), "company_id": self.company_id, "resource": resource, "resource_order": 1}
    row |= {"source_id": source_id or (dto or {}).get("id") or f"source-{n}", "state": state, "receipt": receipt, **sealed, **over}
    return str(await insert_row(self.session, "migration_job_chunks", **row))

  async def run(self, budget_ms: float = 60_000, *, alone: bool = True) -> dict[str, int]:
    """One run of the worker, once the job is due."""
    await self.session.execute(text("UPDATE migration_jobs SET next_attempt_at = NULL WHERE id = CAST(:j AS uuid)"), {"j": self.id})
    with capture_logs() as logs:
      result = await worker.run_provider_migration_worker(self.worker_session, job_id=self.id if alone else None, budget_ms=budget_ms)
    self.logs += logs
    return result

  async def row(self) -> dict[str, Any]:
    found = await self.session.execute(text("SELECT * FROM migration_jobs WHERE id = CAST(:j AS uuid)"), {"j": self.id})
    return dict(found.mappings().one())

  async def is_(self, **expected: Any) -> bool:
    row = await self.row()
    actual = {key: row[key] for key in expected}
    assert actual == expected
    return True

  async def chunks(self, column: str = "state") -> dict[str, Any]:
    """The column by source id, in the order the chunks were added."""
    found = await self.session.execute(
      text(f"SELECT source_id, {column} AS value FROM migration_job_chunks WHERE job_id = CAST(:j AS uuid) ORDER BY resource_order, id"), {"j": self.id}
    )
    return {row.source_id: row.value for row in found}

  async def set_chunks(self, state: str) -> None:
    await self.session.execute(text("UPDATE migration_job_chunks SET state = :s WHERE job_id = CAST(:j AS uuid)"), {"s": state, "j": self.id})

  def named(self, *names: str) -> list[tuple[Any, ...]]:
    """The arguments of the recorded calls after the claim's (job, worker, attempt)."""
    return [args[3:] for name, args, _ in self.calls if name in names]

  @property
  def order(self) -> list[str]:
    return [name for name, _, _ in self.calls]

  @property
  def committed(self) -> list[dict[str, Any]]:
    return [record for (records,) in self.named("commit_provider_migration_records") for record in records]

  @property
  def releases(self) -> list[tuple[str | None, int]]:
    return [(kwargs.get("error_code"), kwargs.get("retry_seconds", 0)) for name, _, kwargs in self.calls if name == "release_provider_migration_job"]

  def logged(self, event: str, level: str = "warning") -> list[Any]:
    return [entry for entry in self.logs if entry["event"] == event and entry["log_level"] == level]


def page_of(*items: dict[str, Any], next_page: int | None = None, total: int | None = None) -> dict[str, Any]:
  return {"items": list(items), "nextPage": next_page, "total": len(items) if total is None else total}


def _as_listed(_provider: str, _token: str, _company: Any, listed: list[Any], _budget: float) -> HydratedParties:
  """A provider whose list carries the detail: the pass hands the list form back untouched."""
  return HydratedParties(list(listed))


def worker_fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "provider-worker-unit-test-only")
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent")
  fakes.patch(provider_client, "fetch_company_info_direct")
  fakes.patch(provider_data_fetcher, "fetch_migration_page")
  fakes.patch(provider_data_fetcher, "hydrate_customers", _as_listed)
  fakes.patch(provider_data_fetcher, "hydrate_suppliers", _as_listed)
  for name in ("hydrate_sales_invoices", "hydrate_supplier_invoices"):
    fakes.patch(provider_data_fetcher, name, lambda _provider, _token, _company, listed, _budget: HydratedInvoices(list(listed)))
  return fakes
