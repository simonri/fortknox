"""Port of tests/pg/bank-aggregator.pg.test.ts (27): migration 20261012120000, Open Payments beside Enable Banking.
Every row without an aggregator is 'enable_banking' and behaves as before; the Enable Banking contracts themselves stay
pinned by the other test_pg_bank_* suites.

The RPCs are Python ports (pg_world's conventions); the column checks, the immutable aggregator, the unique consent and
the revocation fence are the database's. finalize_open_payments_consent's "is not callable by a signed-in user" was the
RPC's EXECUTE grant, so it asserts what replaced it: no SQL function of that name is left for a database caller
(DECISIONS banking.tests.01).
"""

import json
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.bank_session_revocation import claim_bank_session_revocation, finish_bank_session_revocation
from api.cash_accounts.configuration import attach_shared_bank_session, read_bank_configuration
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.cash_accounts.supersession import supersede_enable_banking_connection
from api.open_banking.supersede import supersede_bank_connections
from api.tests.banking.pg_world import Refused, as_service, as_user, bank_configuration_token, refusal, rows, scalar, subset
from api.tests.fixtures.pg import Seeded, insert_company_member, seed_company
from api.transactions.bank_feed_finalize import finalize_open_payments_consent
from api.transactions.ingest_route import insert_bank_transaction_rpc, resolve_bank_ingest_route_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE8050000000052131234567"
UID = "ACC003"
FAR = datetime(2099, 1, 1, tzinfo=UTC)
UNSET: Any = object()

INSERT_CASH = """INSERT INTO cash_accounts(id, company_id, ledger_account, currency, source, bank_connection_id, external_uid, iban, enabled)
                 VALUES (:id, :c, :ledger, 'SEK', :source, :conn, :uid, :iban, true)"""


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def refused(self, call: Awaitable[Any]) -> Refused:
    return await refusal(self.session, call)

  async def connection(
    self,
    *,
    aggregator: str | None = None,
    status: str = "active",
    session_id: str | None = UNSET,
    accounts: list[Any] | None = None,
    bank: str = "SEB",
    company: UUID | None = None,
    expires: datetime | None = None,
    bic: str | None = UNSET,
    consent_attempt: dict[str, Any] | None = None,
  ) -> str:
    id_ = str(uuid4())
    if bic is UNSET:
      bic = "ESSESESS" if aggregator == "open_payments" else None
    values: dict[str, Any] = {
      "id": id_,
      "company_id": company or self.owner.company_id,
      "user_id": self.owner.user_id,
      "provider": "seb-se",
      "bank_name": bank,
      "status": status,
      "session_id": str(uuid4()) if session_id is UNSET else session_id,
      "accounts_data": json.dumps(accounts or []),
      "consent_expires": expires,
    }
    # An omitted column takes its default.
    optional = {"aggregator": aggregator, "bic": bic, "consent_attempt": json.dumps(consent_attempt) if consent_attempt else None}
    values |= {column: value for column, value in optional.items() if value is not None}
    marks = [f"CAST(:{c} AS jsonb)" if c in ("accounts_data", "consent_attempt") else f":{c}" for c in values]
    await self.sql(f"INSERT INTO bank_connections({', '.join(values)}) VALUES ({', '.join(marks)})", **values)
    return id_

  async def row(self, id_: str) -> dict[str, Any]:
    return (await rows(self.session, "SELECT * FROM bank_connections WHERE id = :id", id=id_))[0]

  async def set_accounts(self, id_: str, accounts: list[Any]) -> None:
    await self.sql("UPDATE bank_connections SET accounts_data = CAST(:a AS jsonb) WHERE id = :id", a=json.dumps(accounts), id=id_)

  async def set_status(self, id_: str, status: str) -> None:
    await self.sql("UPDATE bank_connections SET status = :s WHERE id = :id", s=status, id=id_)

  async def cash_account(self, connection_id: str, uid: str, *, source: str, ledger: str = "1930") -> UUID:
    id_ = uuid4()
    await self.sql(INSERT_CASH, id=id_, c=self.owner.company_id, ledger=ledger, source=source, conn=connection_id, uid=uid, iban=IBAN)
    return id_

  async def raw_document(self, owner: Seeded) -> str:
    id_ = str(uuid4())
    await self.sql(
      """INSERT INTO document_attachments(id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
         VALUES (:id, :u, :c, 'psd2-response.json', 'application/json', 2, :path, :sha, 'api')""",
      id=id_,
      u=owner.user_id,
      c=owner.company_id,
      path=f"documents/{owner.company_id}/{id_}.json",
      sha=uuid4().hex.ljust(64, "0"),
    )
    return id_


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner = await seed_company(session)
  await as_service(session)
  return World(session, owner)


class TestAggregatorColumn:
  async def test_defaults_every_row_to_enable_banking_and_accepts_only_the_two_aggregators(self, w: World) -> None:
    id_ = await w.connection()
    assert (await w.row(id_))["aggregator"] == "enable_banking"
    assert (await w.refused(w.connection(aggregator="tink"))).code == "23514"

  async def test_requires_the_bank_bic_on_an_open_payments_row_and_a_valid_one_on_any_row(self, w: World) -> None:
    await w.connection(aggregator="open_payments")
    await w.connection(bic=None)
    assert (await w.refused(w.connection(aggregator="open_payments", bic=None))).code == "23514"
    assert (await w.refused(w.connection(bic="seb"))).code == "23514"

  async def test_keeps_the_sparbank_id_and_the_consent_attempt_as_plain_columns_with_shape_checks(self, w: World) -> None:
    attempt = {"method": "qr", "state": "pending"}
    id_ = await w.connection(aggregator="open_payments", bic="SWEDSESS", consent_attempt=attempt)
    await w.sql("UPDATE bank_connections SET affiliated_aspsp_id = '08999' WHERE id = :id", id=id_)
    assert subset(await w.row(id_), {"affiliated_aspsp_id": "08999", "consent_attempt": attempt})
    for change in ("consent_attempt = '[]'", "affiliated_aspsp_id = ''"):
      assert (await w.refused(w.sql(f"UPDATE bank_connections SET {change} WHERE id = :id", id=id_))).code == "23514"

  async def test_never_changes_after_insert(self, w: World) -> None:
    id_ = await w.connection()
    refused = await w.refused(w.sql("UPDATE bank_connections SET aggregator = 'open_payments' WHERE id = :id", id=id_))
    assert refused == Refused("23514", "BANK_CONNECTION_AGGREGATOR_IMMUTABLE")
    await w.set_status(id_, "expired")

  async def test_holds_one_open_payments_consent_in_one_row_while_enable_banking_sessions_stay_shareable(self, w: World) -> None:
    consent = str(uuid4())
    await w.connection(aggregator="open_payments", session_id=consent)
    assert (await w.refused(w.connection(aggregator="open_payments", session_id=consent, bank="Other"))).code == "23505"
    other = await seed_company(w.session)
    shared = str(uuid4())
    await w.connection(session_id=shared)
    await w.connection(session_id=shared, company=other.company_id)
    # The same string under the other aggregator is a different session.
    await w.connection(session_id=consent)

  async def test_names_the_aggregator_and_the_bank_in_the_configuration_snapshot_without_changing_its_token(self, w: World) -> None:
    eb = await w.connection()
    op = await w.connection(aggregator="open_payments")
    eb_snapshot = await read_bank_configuration(w.session, w.owner.company_id, eb)
    op_snapshot = await read_bank_configuration(w.session, w.owner.company_id, op)
    assert subset(eb_snapshot["connection"], {"aggregator": "enable_banking", "bic": None})
    assert subset(op_snapshot["connection"], {"aggregator": "open_payments", "bic": "ESSESESS"})
    assert eb_snapshot["token"] == op_snapshot["token"]

  async def test_lets_cash_accounts_carry_an_open_payments_source(self, w: World) -> None:
    insert = "INSERT INTO cash_accounts(company_id, ledger_account, currency, source) VALUES (:c, :l, 'SEK', :s)"
    await w.sql(insert, c=w.owner.company_id, l="1931", s="open_payments")
    assert (await w.refused(w.sql(insert, c=w.owner.company_id, l="1932", s="tink"))).code == "23514"


class TestProviderSessionNamespaces:
  async def claimed_then_undone(self, w: World, namespace: str, session_id: str) -> Any:
    """The TS's claim inside SAVEPOINT ... ROLLBACK TO SAVEPOINT."""
    savepoint = await w.session.begin_nested()
    try:
      return await claim_bank_session_revocation(w.session, namespace, session_id)
    finally:
      await savepoint.rollback()

  async def test_counts_only_holders_of_the_namespace_being_revoked(self, w: World) -> None:
    shared = {"claimed": False, "reason": "shared"}
    session_id = str(uuid4())
    await w.connection(aggregator="open_payments", session_id=session_id)
    assert await self.claimed_then_undone(w, "openpayments", session_id) == shared
    # Enable Banking never counts an Open Payments holder, and the reverse.
    assert (await self.claimed_then_undone(w, "enablebanking", session_id))["claimed"] is True
    eb_session = str(uuid4())
    await w.connection(session_id=eb_session)
    assert await self.claimed_then_undone(w, "enablebanking", eb_session) == shared
    assert (await self.claimed_then_undone(w, "openpayments", eb_session))["claimed"] is True

  async def test_fences_a_revoked_consent_only_within_its_own_namespace(self, w: World) -> None:
    session_id = str(uuid4())
    started: Any = await claim_bank_session_revocation(w.session, "openpayments", session_id)
    assert started["claimed"] is True
    fenced = await w.refused(w.connection(aggregator="open_payments", session_id=session_id))
    assert fenced == Refused("PT409", "BANK_SESSION_REVOCATION_STARTED")
    await w.connection(session_id=session_id)
    assert await finish_bank_session_revocation(w.session, "openpayments", session_id, started["token"], True) is True

  async def test_still_refuses_a_bank_label_passed_as_a_namespace(self, w: World) -> None:
    invalid = Refused("22023", "BANK_SESSION_PROVIDER_INVALID")
    assert await w.refused(claim_bank_session_revocation(w.session, "seb-se", str(uuid4()))) == invalid
    nothing: Any = None
    assert (await w.refused(claim_bank_session_revocation(w.session, nothing, str(uuid4())))).code == "22023"


class TestTransactionInsertionPerAggregator:
  async def routed(self, w: World, aggregator: str, ledger: str = "1930") -> tuple[str, dict[str, Any]]:
    account = {"uid": UID, "currency": "SEK", "iban": IBAN, "enabled": True, "ledger_account": ledger}
    connection_id = await w.connection(aggregator=aggregator, accounts=[account])
    await w.cash_account(connection_id, UID, source=aggregator, ledger=ledger)
    return connection_id, await resolve_bank_ingest_route_rpc(w.session, w.owner.company_id, connection_id, UID, "SEK")

  async def insert(self, w: World, target: tuple[str, dict[str, Any]], **payload: Any) -> dict[str, Any]:
    connection_id, route = target
    transaction = {"external_id": str(uuid4()), "date": "2026-09-28", "amount": -29, "currency": "SEK", "description": "BANK FEE", **payload}
    return await insert_bank_transaction_rpc(w.session, w.owner.company_id, w.owner.user_id, connection_id, UID, "SEK", route["token"], transaction)

  async def test_names_the_aggregator_and_the_bank_in_the_ingest_route_with_the_token_unchanged_in_shape(self, w: World) -> None:
    eb, eb_route = await self.routed(w, "enable_banking")
    assert subset(eb_route, {"aggregator": "enable_banking", "bic": None, "connectionId": eb, "ledgerAccount": "1930"})
    _, op_route = await self.routed(w, "open_payments", "1931")
    assert subset(op_route, {"aggregator": "open_payments", "bic": "ESSESESS", "ledgerAccount": "1931"})
    assert re.fullmatch(r"[0-9a-f]{32}", op_route["token"])

  async def test_labels_an_enable_banking_row_enable_banking_whatever_the_payload_claims(self, w: World) -> None:
    eb = await self.routed(w, "enable_banking")
    own = await self.insert(w, eb, import_source="enable_banking")
    assert subset(own, {"import_source": "enable_banking", "end_to_end_id": None, "value_date": None})
    assert (await self.insert(w, eb, import_source="open_payments"))["import_source"] == "enable_banking"
    assert subset(await self.insert(w, eb), {"import_source": "enable_banking", "provider_transaction_id": None})

  async def test_labels_an_open_payments_row_open_payments_and_keeps_what_the_aggregator_reported_the_archive_link_included(self, w: World) -> None:
    op = await self.routed(w, "open_payments")
    page = await w.raw_document(w.owner)
    reported = {"end_to_end_id": "E2E-4711", "provider_transaction_id": "SBX-TX-20260818-0042", "reference": "4711000000009"}
    tx = await self.insert(w, op, import_source="enable_banking", value_date="2026-09-29", raw_document_id=page, **reported)
    assert subset(tx, {"import_source": "open_payments", "value_date": date(2026, 9, 29), **reported})
    assert (str(tx["bank_connection_id"]), str(tx["raw_document_id"])) == (op[0], page)

  async def test_still_refuses_a_raw_document_of_another_company(self, w: World) -> None:
    op = await self.routed(w, "open_payments")
    foreign = await w.raw_document(await seed_company(w.session))
    assert await w.refused(self.insert(w, op, raw_document_id=foreign)) == Refused("22023", "BANK_INGEST_TRANSACTION_INVALID")


class TestCashAccountSourcePerAggregator:
  @pytest.mark.parametrize("aggregator", ["enable_banking", "open_payments"])
  async def test_promotes_an_account_with_that_source(self, w: World, aggregator: str) -> None:
    account = {"uid": UID, "currency": "SEK", "iban": IBAN, "enabled": True}
    connection_id = await w.connection(aggregator=aggregator, status="pending_selection", accounts=[account])
    payload = {"bank_connection_id": connection_id, "external_uid": UID, "currency": "SEK", "ledger_account": "1930", "iban": IBAN, "enabled": True}
    result = await promote_psd2_cash_account(w.session, w.owner.company_id, payload)
    assert await scalar(w.session, "SELECT source FROM cash_accounts WHERE id = :id", id=result["cashAccountId"]) == aggregator


class TestSupersessionAndSharingStayWithinOneAggregator:
  ACCOUNT = {"uid": UID, "currency": "SEK", "iban": IBAN, "enabled": True}

  async def supersede(self, w: World, survivor: str, session_id: str) -> list[str]:
    token = await bank_configuration_token(w.session, w.owner.company_id)
    result = await supersede_bank_connections(w.session, w.owner.company_id, w.owner.user_id, UUID(survivor), token, session_id, [])
    return [str(r["id"]) for r in result["superseded"]]

  async def test_never_lets_one_aggregator_supersede_the_other_for_the_same_bank_and_account(self, w: World) -> None:
    eb = await w.connection(status="expired", accounts=[self.ACCOUNT])
    op_session, eb_session = str(uuid4()), str(uuid4())
    op = await w.connection(aggregator="open_payments", status="pending_selection", session_id=op_session, accounts=[self.ACCOUNT])
    assert await self.supersede(w, op, op_session) == []
    assert (await w.row(eb))["status"] == "expired"

    eb_new = await w.connection(status="pending_selection", session_id=eb_session, accounts=[self.ACCOUNT])
    assert await self.supersede(w, eb_new, eb_session) == [eb]
    assert (await w.row(op))["status"] == "pending_selection"

  async def test_refuses_to_share_an_open_payments_consent_with_another_company(self, w: World) -> None:
    target = await seed_company(w.session)
    await insert_company_member(w.session, target.company_id, w.owner.user_id, "owner")
    op = await w.connection(aggregator="open_payments", accounts=[self.ACCOUNT], expires=FAR)
    refused = await w.refused(attach_shared_bank_session(w.session, target.company_id, w.owner.user_id, op))
    assert refused == Refused("P0002", "BANK_REUSABLE_SESSION_NOT_FOUND")
    eb = await w.connection(accounts=[self.ACCOUNT], expires=FAR)
    attached = await attach_shared_bank_session(w.session, target.company_id, w.owner.user_id, eb)
    assert (await w.row(attached["connection_id"]))["aggregator"] == "enable_banking"


class TestFinalizeOpenPaymentsConsent:
  FIRST = {"uid": UID, "iban": IBAN, "currency": "SEK", "name": "Business Account", "enabled": True}
  SECOND = {"uid": "ACC001", "iban": "SE7750000000056990607246", "currency": "SEK", "name": "Personal Checking Account", "enabled": False}
  ACCOUNTS = [{**FIRST, "ledger_account": "1999", "dedup_scope": "injected"}, SECOND]

  async def pending(self, w: World, consent: str, attempt: dict[str, Any] | None = None) -> str:
    return await w.connection(aggregator="open_payments", status="pending", session_id=consent, consent_attempt=attempt)

  async def finalize(self, w: World, id_: str, consent: str, accounts: list[Any] | None = None, actor: UUID | None = None) -> dict[str, Any]:
    given = self.ACCOUNTS if accounts is None else accounts
    return await finalize_open_payments_consent(w.session, w.owner.company_id, actor or w.owner.user_id, id_, consent, "2027-03-29T00:00:00Z", given)

  async def test_turns_the_pending_attempt_into_a_connection_awaiting_account_selection_once(self, w: World) -> None:
    consent = str(uuid4())
    id_ = await self.pending(w, consent, {"method": "qr", "state": "pending", "started_at": "2026-10-12T10:00:00Z"})
    await w.sql("UPDATE bank_connections SET authorization_id = 'auth-1' WHERE id = :id", id=id_)
    first = await self.finalize(w, id_, consent)
    assert first == {"connection_id": id_, "superseded": [], "already_finalized": False, "accounts": [self.FIRST, self.SECOND]}
    after = await w.row(id_)
    assert subset(after, {"status": "pending_selection", "authorization_id": None, "consent_attempt": None})
    assert after["consent_expires"] == datetime(2027, 3, 29, tzinfo=UTC)
    again = await self.finalize(w, id_, consent)
    assert subset(again, {"connection_id": id_, "already_finalized": True, "accounts": after["accounts_data"]})

  async def test_keeps_what_the_selection_step_needs_of_the_attempt_and_drops_the_rest(self, w: World) -> None:
    consent = str(uuid4())
    kept = {"replace_connection_id": str(uuid4()), "extended_history_days": 760, "listing_only": True}
    id_ = await self.pending(w, consent, {"method": "qr", "state": "pending", "sca_status": "finalised", **kept})
    await self.finalize(w, id_, consent)
    assert (await w.row(id_))["consent_attempt"] == {"selection": kept}

  async def test_supersedes_an_older_open_payments_row_for_the_same_accounts_and_leaves_enable_banking_alone(self, w: World) -> None:
    old_consent, consent = str(uuid4()), str(uuid4())
    old_account = {"uid": UID, "iban": IBAN, "currency": "SEK", "enabled": True, "dedup_scope": IBAN}
    old = await w.connection(aggregator="open_payments", status="expired", session_id=old_consent, accounts=[old_account])
    eb = await w.connection(accounts=[{"uid": "eb-uid", "iban": "SE0000000000000000000099", "currency": "SEK", "enabled": True}])
    id_ = await self.pending(w, consent)
    result = await self.finalize(w, id_, consent)
    assert [{**r, "id": str(r["id"])} for r in result["superseded"]] == [{"id": old, "session_id": old_consent}]
    superseded = await w.row(old)
    assert (superseded["status"], str(superseded["superseded_by"])) == ("revoked", id_)
    assert (await w.row(eb))["status"] == "active"
    assert subset(result["accounts"][0], {"uid": UID, "dedup_scope": IBAN})

  async def test_keeps_the_dedup_scope_an_enable_banking_feed_used_for_the_same_account(self, w: World) -> None:
    earlier = {"uid": "eb-uid", "iban": "SE80 5000 0000 0521 3123 4567", "currency": "SEK", "dedup_scope": "eb-legacy-uid"}
    await w.connection(status="revoked", session_id=None, accounts=[earlier])
    consent = str(uuid4())
    result = await self.finalize(w, await self.pending(w, consent), consent)
    assert subset(result["accounts"][0], {"uid": UID, "dedup_scope": "eb-legacy-uid"})
    assert "dedup_scope" not in result["accounts"][1]

  async def test_leaves_the_scope_open_when_earlier_feeds_disagree_about_it(self, w: World) -> None:
    for bank, scope in (("SEB", "scope-a"), ("SEB 2", "scope-b")):
      account = {"uid": scope, "iban": IBAN, "currency": "SEK", "dedup_scope": scope}
      await w.connection(status="revoked", session_id=None, bank=bank, accounts=[account])
    consent = str(uuid4())
    result = await self.finalize(w, await self.pending(w, consent), consent)
    assert "dedup_scope" not in result["accounts"][0]

  async def test_refuses_an_enable_banking_row_another_consent_bad_accounts_and_a_stranger(self, w: World) -> None:
    consent, op_consent = str(uuid4()), str(uuid4())
    changed, invalid = Refused("PT409", "BANK_CONSENT_CHANGED"), Refused("22023", "BANK_CONSENT_INPUT_INVALID")
    eb = await w.connection(status="pending", session_id=consent)
    assert await w.refused(self.finalize(w, eb, consent)) == Refused("P0002", "BANK_CONNECTION_NOT_FOUND")
    id_ = await self.pending(w, op_consent)
    assert await w.refused(self.finalize(w, id_, str(uuid4()))) == changed
    assert await w.refused(self.finalize(w, id_, op_consent, [{"uid": "x", "currency": "sek", "enabled": True}])) == invalid
    assert await w.refused(self.finalize(w, id_, op_consent, [self.SECOND, self.SECOND])) == invalid
    stranger = await seed_company(w.session)
    denied = await w.refused(self.finalize(w, id_, op_consent, actor=stranger.user_id))
    assert denied == Refused("42501", "BANK_CONSENT_ACTOR_DENIED")
    await w.set_status(id_, "error")
    assert await w.refused(self.finalize(w, id_, op_consent)) == changed

  async def test_is_not_callable_by_a_signed_in_user(self, w: World) -> None:
    assert await scalar(w.session, "SELECT count(*) FROM pg_proc WHERE proname = 'finalize_open_payments_consent'") == 0


@dataclass(frozen=True, slots=True)
class Switch:
  """A live Enable Banking row with a bound cash account and one transaction, and the Open Payments row taking over."""

  w: World
  eb: str
  op: str
  cash_id: UUID
  tx_id: UUID

  async def supersede(self, new: str | None = None, old: str | None = None, actor: UUID | None = None) -> dict[str, Any]:
    owner = self.w.owner
    return await supersede_enable_banking_connection(self.w.session, owner.company_id, actor or owner.user_id, new or self.op, old or self.eb)


class TestSupersedeEnableBankingConnection:
  """Switching a bank to Open Payments."""

  EB_ACCOUNT = {"uid": "eb-uid", "iban": IBAN, "currency": "SEK", "enabled": True, "ledger_account": "1930", "dedup_scope": "eb-legacy-scope"}
  OP_ACCOUNT = {"uid": UID, "iban": "SE80 5000 0000 0521 3123 4567", "currency": "SEK", "enabled": True}

  @pytest_asyncio.fixture
  async def s(self, w: World) -> Switch:
    eb = await w.connection(accounts=[self.EB_ACCOUNT])
    op = await w.connection(aggregator="open_payments", status="pending_selection", accounts=[self.OP_ACCOUNT])
    cash_id, tx_id = await w.cash_account(eb, "eb-uid", source="enable_banking"), uuid4()
    await w.sql(
      """INSERT INTO transactions(id, company_id, user_id, currency, date, amount, description, cash_account_id, bank_connection_id, import_source)
         VALUES (:id, :c, :u, 'SEK', '2026-09-01', -100, 'Switch fixture', :cash, :conn, 'enable_banking')""",
      id=tx_id,
      c=w.owner.company_id,
      u=w.owner.user_id,
      cash=cash_id,
      conn=eb,
    )
    return Switch(w, eb, op, cash_id, tx_id)

  async def test_moves_the_transactions_releases_the_cash_account_claim_revokes_the_enable_banking_row_and_carries_the_dedup_scope(
    self, w: World, s: Switch
  ) -> None:
    carried = [{**self.OP_ACCOUNT, "dedup_scope": "eb-legacy-scope"}]
    eb_session = (await w.row(s.eb))["session_id"]
    await as_user(w.session, w.owner.user_id)
    assert await s.supersede() == {
      "superseded": [{"id": s.eb, "session_id": eb_session}],
      "accounts": carried,
      "moved_transactions": 1,
      "released_cash_accounts": 1,
    }
    assert await rows(w.session, "SELECT bank_connection_id, cash_account_id, import_source FROM transactions WHERE id = :id", id=s.tx_id) == [
      {"bank_connection_id": UUID(s.op), "cash_account_id": s.cash_id, "import_source": "enable_banking"}
    ]
    assert await rows(w.session, "SELECT bank_connection_id, external_uid, ledger_account FROM cash_accounts WHERE id = :id", id=s.cash_id) == [
      {"bank_connection_id": None, "external_uid": None, "ledger_account": "1930"}
    ]
    old = await w.row(s.eb)
    assert subset(old, {"status": "revoked", "session_id": None, "superseded_by": UUID(s.op)})
    assert isinstance(old["superseded_at"], datetime)
    assert subset(await w.row(s.op), {"status": "pending_selection", "accounts_data": carried})

  async def test_leaves_a_cash_row_the_selection_already_adopted_with_the_open_payments_row(self, w: World, s: Switch) -> None:
    await w.sql(
      "UPDATE cash_accounts SET bank_connection_id = :op, external_uid = :uid, source = 'open_payments' WHERE id = :id", op=s.op, uid=UID, id=s.cash_id
    )
    assert subset(await s.supersede(), {"moved_transactions": 1, "released_cash_accounts": 0})
    assert await scalar(w.session, "SELECT bank_connection_id FROM cash_accounts WHERE id = :id", id=s.cash_id) == UUID(s.op)

  async def test_keeps_an_explicit_scope_on_the_open_payments_row_and_refuses_an_ambiguous_enable_banking_one(self, w: World, s: Switch) -> None:
    await w.set_accounts(s.op, [{**self.OP_ACCOUNT, "dedup_scope": "custom"}])
    savepoint = await w.session.begin_nested()
    assert (await s.supersede())["accounts"][0]["dedup_scope"] == "custom"
    await savepoint.rollback()
    await w.set_accounts(s.eb, [self.EB_ACCOUNT, {**self.EB_ACCOUNT, "uid": "eb-2", "dedup_scope": "other-scope"}])
    await w.set_accounts(s.op, [self.OP_ACCOUNT])
    assert await w.refused(s.supersede()) == Refused("PT409", "BANK_SUPERSEDE_SCOPE_AMBIGUOUS")

  async def test_refuses_the_wrong_aggregators_a_revoked_or_superseded_row_the_same_row_twice_a_stranger_and_an_unknown_row(self, w: World, s: Switch) -> None:
    changed = Refused("PT409", "BANK_CONFIGURATION_CHANGED")
    assert await w.refused(s.supersede(s.eb, s.op)) == changed
    assert (await w.refused(s.supersede(s.op, s.op))).code == "PT409"
    await w.sql("UPDATE bank_connections SET status = 'revoked', session_id = NULL WHERE id = :id", id=s.eb)
    assert await w.refused(s.supersede()) == changed
    await w.set_status(s.eb, "active")
    await w.set_status(s.op, "pending")
    assert (await w.refused(s.supersede())).code == "PT409"
    await w.set_status(s.op, "pending_selection")
    stranger = await seed_company(w.session)
    assert await w.refused(s.supersede(actor=stranger.user_id)) == Refused("42501", "BANK_SUPERSEDE_ACTOR_DENIED")
    assert await w.refused(s.supersede(old=str(uuid4()))) == Refused("P0002", "BANK_CONNECTION_NOT_FOUND")
