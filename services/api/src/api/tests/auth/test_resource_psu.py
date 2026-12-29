"""Port of src/lib/auth/__tests__/resource-psu.test.ts against the migrated database.

The TS test mocked supabase-js and the BankID cipher; here the rows are real (bank_connection_psus,
payment_batch_psus) and the cipher is the real AES-GCM under a test key. A refusal the TS staged in its table mock is
a `Refusing` session: it raises a driver error with the SQLSTATE for statements on the named table and passes every
other statement to the real session.
"""

import json
import re
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.bankid import decrypt_stored_personal_number, encrypt_personal_number_for_storage
from api.auth.resource_psu import (
  StoredBatchSigner,
  StoredConnectionPsu,
  remember_batch_psu,
  remember_connection_psu,
  signer_ip_address,
  stored_batch_psu,
  stored_batch_signer,
  stored_connection_psu,
)
from api.settings import settings
from api.tests.banking.conftest import insert_bank_connection
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

NUMBER = "199001011239"
UUID_TEXT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@pytest.fixture(autouse=True)
def _bankid_key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)


class DriverError(Exception):
  """What asyncpg raises: the SQLSTATE and the server's message."""

  def __init__(self, sqlstate: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate
    self.message = message


class Refusing:
  """The session, except that statements matching `refuse(sql)` raise the error it answers (once each, in order)."""

  def __init__(self, session: AsyncSession, refuse: Callable[[str], DriverError | None]) -> None:
    self._session = session
    self._refuse = refuse
    self.statements: list[str] = []

  def begin_nested(self) -> Any:
    return self._session.begin_nested()

  async def execute(self, statement: Any, params: Any = None) -> Any:
    sql = str(statement)
    self.statements.append(sql)
    error = self._refuse(sql)
    if error is not None:
      raise error
    return await self._session.execute(statement, params)


def warnings(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == "warning"]


def expect_no_number_logged(logs: list[dict[str, Any]]) -> None:
  """No log line may ever carry the personnummer, in any form. The random row ids are left out: one can hold "1239"."""
  dumped = UUID_TEXT.sub("", json.dumps(logs, default=str))
  for fragment in ("19900101", "900101", "1239"):
    assert fragment not in dumped


async def world(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  seeded = await seed_company(session)
  connection_id = await insert_bank_connection(session, seeded.company_id, seeded.user_id)
  batch_id = await scalar(
    session,
    "INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, order_count, total_amount, currency) "
    + "VALUES (:c, :u, 'open_payments', 'payment', 1, 1000, 'SEK') RETURNING id",
    c=seeded.company_id,
    u=seeded.user_id,
  )
  return seeded.company_id, connection_id, batch_id


async def batch_row(session: AsyncSession, batch_id: UUID) -> dict[str, Any] | None:
  row = (
    (await session.execute(text("SELECT company_id, psu_id_enc, psu_ip_address AS ip FROM payment_batch_psus WHERE batch_id = :b"), {"b": batch_id}))
    .mappings()
    .first()
  )
  if not row:
    return None
  return {**row, "ip": str(row["ip"]) if row["ip"] is not None else None}


@pytest.mark.asyncio
class TestThePsuIdABankConsentWasCreatedWith:
  async def test_reads_back_the_stored_number_with_its_source_and_none_when_none_is_kept(self, session: AsyncSession) -> None:
    company_id, connection_id, _ = await world(session)
    with capture_logs() as logs:
      assert await stored_connection_psu(session, connection_id) is None
      await session.execute(
        text("INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:k, :c, :e, 'signatory_link')"),
        {"k": connection_id, "c": company_id, "e": encrypt_personal_number_for_storage(NUMBER)},
      )
      assert await stored_connection_psu(session, connection_id) == StoredConnectionPsu(NUMBER, "signatory_link")
      assert await stored_connection_psu(session, uuid4()) is None
    assert warnings(logs) == []

  async def test_falls_back_with_one_warn_line_and_no_value_when_the_stored_number_cannot_be_decrypted(self, session: AsyncSession) -> None:
    company_id, connection_id, _ = await world(session)
    await session.execute(
      text("INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:k, :c, :e, 'typed')"),
      {"k": connection_id, "c": company_id, "e": "\\xdeadbeef"},
    )
    with capture_logs() as logs:
      assert await stored_connection_psu(session, connection_id) is None
    warned = warnings(logs)
    assert len(warned) == 1
    assert warned[0]["event"] == "stored PSU-ID could not be decrypted; falling back"
    assert warned[0]["connectionId"] == str(connection_id)
    assert set(warned[0]) == {"event", "log_level", "connectionId"}
    expect_no_number_logged(logs)

  async def test_falls_back_with_one_warn_line_when_the_row_cannot_be_read(self, session: AsyncSession) -> None:
    _, connection_id, _ = await world(session)
    refusing = Refusing(
      session, lambda sql: DriverError("42501", "permission denied for table bank_connection_psus") if "bank_connection_psus" in sql else None
    )
    with capture_logs() as logs:
      assert await stored_connection_psu(refusing, connection_id) is None  # type: ignore[arg-type]
    assert len(warnings(logs)) == 1
    assert warnings(logs)[0]["message"] == "permission denied for table bank_connection_psus"
    expect_no_number_logged(logs)

  async def test_upserts_the_number_encrypted_by_connection_id_and_writes_nothing_for_an_invalid_one(self, session: AsyncSession) -> None:
    company_id, connection_id, _ = await world(session)
    await remember_connection_psu(session, connection_id=connection_id, company_id=company_id, personal_number="900101-1239", source="typed")
    row = (await session.execute(text("SELECT company_id, psu_id_enc, source FROM bank_connection_psus WHERE connection_id = :k"), {"k": connection_id})).one()
    assert (row.company_id, row.source) == (company_id, "typed")
    assert NUMBER not in row.psu_id_enc
    assert decrypt_stored_personal_number(row.psu_id_enc) == NUMBER

    # A new consent for the same row overwrites (onConflict connection_id).
    await remember_connection_psu(session, connection_id=connection_id, company_id=company_id, personal_number=NUMBER, source="on_file")
    assert await scalar(session, "SELECT source FROM bank_connection_psus WHERE connection_id = :k", k=connection_id) == "on_file"

    refusing = Refusing(session, lambda _sql: None)
    await remember_connection_psu(refusing, connection_id=connection_id, company_id=company_id, personal_number="12345", source="typed")  # type: ignore[arg-type]
    await remember_connection_psu(refusing, connection_id=connection_id, company_id=company_id, personal_number=None, source="typed")  # type: ignore[arg-type]
    assert refusing.statements == []

  async def test_never_fails_the_caller_when_the_write_fails_one_warn_line_no_value(self, session: AsyncSession) -> None:
    company_id, connection_id, _ = await world(session)
    refusing = Refusing(session, lambda sql: DriverError("XX000", "insert failed") if "bank_connection_psus" in sql else None)
    with capture_logs() as logs:
      await remember_connection_psu(refusing, connection_id=connection_id, company_id=company_id, personal_number=NUMBER, source="on_file")  # type: ignore[arg-type]
    assert len(warnings(logs)) == 1
    expect_no_number_logged(logs)
    # The caller's transaction is intact.
    assert await scalar(session, "SELECT count(*) FROM bank_connections WHERE id = :k", k=connection_id) == 1


@pytest.mark.asyncio
class TestThePsuIdASigningsPaymentsWereCreatedWith:
  async def test_stores_it_per_batch_and_reads_it_back_an_undecryptable_one_falls_back_with_a_warn_line(self, session: AsyncSession) -> None:
    company_id, _, batch_id = await world(session)
    with capture_logs() as logs:
      assert await stored_batch_psu(session, batch_id) is None
      await remember_batch_psu(session, batch_id=batch_id, company_id=company_id, personal_number=NUMBER)
      row = await batch_row(session, batch_id)
      assert row is not None
      assert (row["company_id"], row["ip"]) == (company_id, None)
      assert decrypt_stored_personal_number(row["psu_id_enc"]) == NUMBER
      assert await stored_batch_psu(session, batch_id) == NUMBER

      await session.execute(text("UPDATE payment_batch_psus SET psu_id_enc = 'garbage' WHERE batch_id = :b"), {"b": batch_id})
      assert await stored_batch_psu(session, batch_id) is None
    warned = warnings(logs)
    assert len(warned) == 1
    assert (warned[0]["event"], warned[0]["batchId"]) == ("stored PSU-ID could not be decrypted; falling back", str(batch_id))
    expect_no_number_logged(logs)


def test_the_ip_address_a_signing_was_started_from_keeps_only_a_plain_ipv4_or_ipv6_address() -> None:
  assert signer_ip_address(" 203.0.113.10 ") == "203.0.113.10"
  assert signer_ip_address("2001:db8::1") == "2001:db8::1"
  for not_one in (None, "", "unknown", "203.0.113.10, 10.0.0.1", "10.0.0.0/8", "fe80::1%eth0", "999.1.1.1", 42):
    assert signer_ip_address(not_one) is None


@pytest.mark.asyncio
class TestTheIpAddressASigningWasStartedFrom:
  async def test_is_stored_with_the_psu_id_at_the_signing_start_and_left_out_when_it_is_not_an_address(self, session: AsyncSession) -> None:
    company_id, _, batch_id = await world(session)
    await remember_batch_psu(session, batch_id=batch_id, company_id=company_id, personal_number=NUMBER, ip_address="203.0.113.10")
    assert (await batch_row(session, batch_id) or {})["ip"] == "203.0.113.10"

    # No address leaves the one kept earlier for the same signing as it was.
    await remember_batch_psu(session, batch_id=batch_id, company_id=company_id, personal_number=NUMBER, ip_address="not-an-ip")
    assert (await batch_row(session, batch_id) or {})["ip"] == "203.0.113.10"

    refusing = Refusing(session, lambda _sql: None)
    await remember_batch_psu(refusing, batch_id=batch_id, company_id=company_id, personal_number=None, ip_address="203.0.113.10")  # type: ignore[arg-type]
    assert refusing.statements == []

  async def test_never_costs_the_psu_id_a_write_refused_with_the_address_is_made_again_without_it(self, session: AsyncSession) -> None:
    company_id, _, batch_id = await world(session)
    refusing = Refusing(
      session,
      lambda sql: (
        DriverError("PGRST204", "Could not find the 'psu_ip_address' column") if "INSERT INTO payment_batch_psus" in sql and "psu_ip_address" in sql else None
      ),
    )
    with capture_logs() as logs:
      await remember_batch_psu(refusing, batch_id=batch_id, company_id=company_id, personal_number=NUMBER, ip_address="203.0.113.10")  # type: ignore[arg-type]
    assert len(refusing.statements) == 2
    row = await batch_row(session, batch_id)
    assert row is not None
    assert row["ip"] is None
    assert decrypt_stored_personal_number(row["psu_id_enc"]) == NUMBER
    warned = warnings(logs)
    assert len(warned) == 1
    assert warned[0] == {
      "event": "IP address of a payment signing not stored; keeping the PSU-ID alone",
      "log_level": "warning",
      "batchId": str(batch_id),
      "code": "PGRST204",
    }
    assert "203.0.113.10" not in json.dumps(logs, default=str)
    expect_no_number_logged(logs)

  async def test_reads_back_with_the_psu_id_for_the_unattended_calls_none_kept_reads_none(self, session: AsyncSession) -> None:
    company_id, _, batch_id = await world(session)
    with capture_logs() as logs:
      assert await stored_batch_signer(session, batch_id) == StoredBatchSigner(None, None)
      await remember_batch_psu(session, batch_id=batch_id, company_id=company_id, personal_number=NUMBER, ip_address="203.0.113.10")
      assert await stored_batch_signer(session, batch_id) == StoredBatchSigner(NUMBER, "203.0.113.10")
      await session.execute(text("UPDATE payment_batch_psus SET psu_ip_address = NULL WHERE batch_id = :b"), {"b": batch_id})
      assert await stored_batch_signer(session, batch_id) == StoredBatchSigner(NUMBER, None)
    assert warnings(logs) == []

  async def test_reads_the_psu_id_alone_before_the_column_exists_and_falls_back_to_nothing_on_any_other_failure(self, session: AsyncSession) -> None:
    company_id, _, batch_id = await world(session)
    await remember_batch_psu(session, batch_id=batch_id, company_id=company_id, personal_number=NUMBER, ip_address="203.0.113.10")

    missing = Refusing(
      session,
      lambda sql: DriverError("42703", "column payment_batch_psus.psu_ip_address does not exist") if "psu_ip_address" in sql else None,
    )
    assert await stored_batch_signer(missing, batch_id) == StoredBatchSigner(NUMBER, None)  # type: ignore[arg-type]
    assert len(missing.statements) == 2
    assert "psu_ip_address" in missing.statements[0]
    assert "psu_ip_address" not in missing.statements[1]

    denied = Refusing(session, lambda sql: DriverError("42501", "permission denied") if "payment_batch_psus" in sql else None)
    with capture_logs() as logs:
      assert await stored_batch_signer(denied, batch_id) == StoredBatchSigner(None, None)  # type: ignore[arg-type]
    assert len(warnings(logs)) == 1
    expect_no_number_logged(logs)
