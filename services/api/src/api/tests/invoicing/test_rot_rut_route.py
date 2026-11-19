"""Port of src/app/api/invoices/[id]/rot-rut/__tests__/route.test.ts (6): GET /invoices/{id}/rot-rut.

The invoice rows are inserted; the personnummer cipher is salary's (faked with the TS's AES-256-GCM while it is a
stub, so a ciphertext encrypted here decrypts in the route).
"""

from uuid import UUID

import httpx
import pytest
from api.common.port_stub import PortStub
from api.models.user import User
from api.salary import service as salary_service
from api.tests.invoicing.conftest import encrypt_personnummer, insert_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "GET", f"/invoices/{INVOICE_ID}/rot-rut")).status_code == 401


async def test_returns_400_when_the_invoice_id_is_not_a_uuid(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/invoices/not-a-uuid/rot-rut")
  assert res.status_code == 400


async def test_returns_404_when_the_invoice_is_outside_the_active_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  # Scoped by company_id (defense in depth): the same id in another company of the user's is not found.
  other = await make_company(session, user, name="Other AB", active=False)
  await insert_invoice(session, other, user.id, id=INVOICE_ID, deduction_personnummer_encrypted=encrypt_personnummer("199001012385"))
  res = await client.get(f"/invoices/{INVOICE_ID}/rot-rut")
  assert res.status_code == 404


async def test_returns_the_personnummer_masked_as_yyyymmdd_xxxx_never_the_last_four_digits(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(
    session, company, user.id, id=INVOICE_ID, deduction_personnummer_encrypted=encrypt_personnummer("199001012385"), deduction_personnummer_last4="2385"
  )
  res = await client.get(f"/invoices/{INVOICE_ID}/rot-rut")
  assert res.status_code == 200
  assert res.json()["data"] == {"deduction_personnummer_masked": "19900101-XXXX"}
  assert res.headers["Cache-Control"] == "private, no-store"
  # The ciphertext is selected for the decrypt only: the browser must never get it back alongside a mask.
  assert "2385" not in res.text
  assert "deduction_personnummer_encrypted" not in res.text


async def test_returns_null_when_the_invoice_carries_no_personnummer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, deduction_personnummer_encrypted=None)
  res = await client.get(f"/invoices/{INVOICE_ID}/rot-rut")
  assert res.status_code == 200
  assert res.json()["data"]["deduction_personnummer_masked"] is None


async def test_returns_null_instead_of_failing_when_the_stored_ciphertext_cannot_be_decrypted(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, deduction_personnummer_encrypted="deadbeef" * 10)
  res = await client.get(f"/invoices/{INVOICE_ID}/rot-rut")
  assert res.status_code == 200
  assert res.json()["data"]["deduction_personnummer_masked"] is None


async def test_fails_loudly_while_the_salary_cipher_is_a_port_stub(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Not in the TS: a PortStub is not an undecryptable row, so the route must not answer 200 with null (ruling 14)."""

  def stub(_: str) -> str:
    raise PortStub("src/lib/salary/personnummer.ts:decryptPersonnummer")

  monkeypatch.setattr(salary_service, "decrypt_personnummer", stub)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, deduction_personnummer_encrypted=encrypt_personnummer("199001012385"))
  res = await client.get(f"/invoices/{INVOICE_ID}/rot-rut")
  assert res.status_code == 500
  assert "deduction_personnummer_masked" not in res.text
