"""Ports of the account-deletion pg tests, through api.common.account_erasure.anonymize_user_account (the port of the
anonymize_user_account RPC; the erasure itself is the kept SQL erase_user_personal_data).

tests/pg/account-deletion-rpcs.pg.test.ts (issue #342): delete_user_account, which deleted audit rows and cascaded
auth.users, stays gone, and the anonymize-only flow refuses and scrubs as it did. Translated: 'anonymize_user_account
exists and is SECURITY DEFINER' becomes "it is not in SQL any more" (db_objects python_service; the Python entry
point is the one path); 'denies EXECUTE to the anon role at call time' becomes "a caller who is not signed in is
refused" (the RPC's auth.uid() is NULL for anon, so the own-account guard is what refused it after the grant); the
auth.users scrub is the `users` tombstone (email NULL, has_password false; the provider list lives in Auth0).
Dropped under PLAN 4.1 step 4: 'has no EXECUTE grant for anon or PUBLIC, but authenticated has it' (no roles, no
grants).

tests/pg/whatsapp-account-deletion.pg.test.ts (migration 20260803090000): erasure revokes and shreds the WhatsApp
channel, since the users row is a tombstone and its ON DELETE CASCADE never fires.
"""

import hashlib
from uuid import UUID, uuid4

import pytest
from api.common.account_erasure import AccountErasureError, anonymize_user_account
from api.tests.fixtures.pg import insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def upsert_profile(session: AsyncSession, user_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO profiles (id, email, full_name) VALUES (:u, :email, 'PG Real')
      ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, full_name = EXCLUDED.full_name
    """),
    {"u": user_id, "email": f"pg-real-{user_id}@test.invalid"},
  )


async def erase(session: AsyncSession, user_id: UUID) -> None:
  await anonymize_user_account(session, user_id, caller_user_id=user_id)


class TestAccountDeletionRpcs:
  async def test_delete_user_account_no_longer_exists_in_pg_proc(self, session: AsyncSession) -> None:
    n = await scalar(
      session,
      """
      SELECT count(*)::int FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'public' AND p.proname = 'delete_user_account'
      """,
    )
    assert n == 0

  async def test_anonymize_user_account_is_the_python_entry_point_not_a_sql_function(self, session: AsyncSession) -> None:
    n = await scalar(
      session,
      """
      SELECT count(*)::int FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'public' AND p.proname = 'anonymize_user_account'
      """,
    )
    assert n == 0

  async def test_refuses_a_caller_who_is_not_signed_in(self, session: AsyncSession) -> None:
    with pytest.raises(AccountErasureError, match="only delete your own account"):
      await anonymize_user_account(session, uuid4(), caller_user_id=None)

  async def test_refuses_to_anonymize_while_the_user_still_owns_an_active_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    with pytest.raises(AccountErasureError, match="(?i)still owns"):
      await erase(session, seeded.user_id)

  async def test_refuses_to_anonymize_another_user(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    victim_id = await insert_user(session)
    with pytest.raises(AccountErasureError, match="(?i)only delete your own account"):
      await anonymize_user_account(session, victim_id, caller_user_id=user_id)

  async def test_anonymizes_a_company_less_user_scrubs_profile_pii_sets_tombstones(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    await upsert_profile(session, user_id)

    await erase(session, user_id)

    rows = (await session.execute(text("SELECT email, full_name, deleted_at, anonymized_at FROM profiles WHERE id = :u"), {"u": user_id})).all()
    assert len(rows) == 1
    assert rows[0].email is None
    assert rows[0].full_name is None
    assert rows[0].deleted_at is not None
    assert rows[0].anonymized_at is not None

  async def test_scrubs_the_users_tombstone_email_cleared_password_flag_dropped(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    # The TS seeded auth.users' metadata before asserting it was wiped; here the flag must be set first or the
    # assertion proves nothing.
    await session.execute(text("UPDATE users SET has_password = true WHERE id = :u"), {"u": user_id})

    await erase(session, user_id)

    rows = (await session.execute(text("SELECT email, has_password FROM users WHERE id = :u"), {"u": user_id})).all()
    assert len(rows) == 1
    assert tuple(rows[0]) == (None, False)

  async def test_rejects_a_repeat_invocation_against_an_already_anonymized_tombstone(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    await upsert_profile(session, user_id)

    await erase(session, user_id)
    with pytest.raises(AccountErasureError, match="(?i)already deleted"):
      await erase(session, user_id)


# ── WhatsApp channel erasure ──────────────────────────────────────────────────────────────────────────────────


def _hash(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


async def seed_linked_user(session: AsyncSession) -> dict[str, UUID]:
  user_id = await insert_user(session)
  await upsert_profile(session, user_id)
  link_id, conversation_id, message_id, code_id = uuid4(), uuid4(), uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO whatsapp_phone_links (id, user_id, phone_hash, phone_enc, phone_masked, wa_profile_name)
      VALUES (:id, :u, :hash, 'deadbeefcafe', '+46 70 *** ** 67', 'Erased Person')
    """),
    {"id": link_id, "u": user_id, "hash": _hash(str(uuid4()))},
  )
  await session.execute(
    text("""
      INSERT INTO whatsapp_conversations (id, phone_link_id, state, context)
      VALUES (:id, :link, 'awaiting_company', '{"company_options": [{"id": "x", "name": "Bolag AB"}]}'::jsonb)
    """),
    {"id": conversation_id, "link": link_id},
  )
  await session.execute(
    text("""
      INSERT INTO whatsapp_messages
        (id, direction, wamid, sender_phone_hash, phone_link_id, conversation_id, message_type, body_text, raw_payload, processing_status)
      VALUES (:id, 'inbound', :wamid, :sender, :link, :conv, 'text', 'lunch med Anna', '{"from": "46701234567", "type": "text"}'::jsonb, 'done')
    """),
    {"id": message_id, "wamid": f"wamid.{uuid4()}", "sender": _hash("sender"), "link": link_id, "conv": conversation_id},
  )
  await session.execute(
    text("INSERT INTO whatsapp_link_codes (id, user_id, code_hash, expires_at) VALUES (:id, :u, :hash, now() + interval '10 minutes')"),
    {"id": code_id, "u": user_id, "hash": _hash(str(uuid4()))},
  )
  return {"user_id": user_id, "link_id": link_id, "conversation_id": conversation_id, "message_id": message_id, "code_id": code_id}


class TestAnonymizeUserAccountWhatsappChannelErasure:
  async def test_revokes_and_shreds_the_phone_link_so_the_number_stops_resolving(self, session: AsyncSession) -> None:
    seeded = await seed_linked_user(session)

    await erase(session, seeded["user_id"])

    rows = (
      await session.execute(
        text("""
          SELECT revoked_at, phone_enc, phone_masked, wa_profile_name, default_company_id, last_company_id
            FROM whatsapp_phone_links WHERE id = :id
        """),
        {"id": seeded["link_id"]},
      )
    ).all()
    assert len(rows) == 1
    link = rows[0]
    # revoked_at is what the active-link lookup filters on: a revoked link makes every further inbound message take
    # the unknown-sender path, which persists no content at all.
    assert link.revoked_at is not None
    assert link.phone_enc == ""
    assert link.phone_masked == "+** *** ** **"
    assert link.wa_profile_name is None
    assert link.default_company_id is None
    assert link.last_company_id is None

  async def test_nulls_body_text_and_raw_payload_on_every_message_of_that_link(self, session: AsyncSession) -> None:
    seeded = await seed_linked_user(session)

    await erase(session, seeded["user_id"])

    rows = (await session.execute(text("SELECT body_text, raw_payload, wamid FROM whatsapp_messages WHERE id = :id"), {"id": seeded["message_id"]})).all()
    assert len(rows) == 1
    assert rows[0].body_text is None
    assert rows[0].raw_payload is None
    # The skeleton survives: "a message existed" stays auditable.
    assert rows[0].wamid is not None

  async def test_resets_the_conversation_and_deletes_outstanding_link_codes(self, session: AsyncSession) -> None:
    seeded = await seed_linked_user(session)

    await erase(session, seeded["user_id"])

    conversation = (
      await session.execute(text("SELECT state, context, company_id FROM whatsapp_conversations WHERE id = :id"), {"id": seeded["conversation_id"]})
    ).one()
    assert conversation.state == "idle"
    assert conversation.context == {}
    assert conversation.company_id is None

    assert await scalar(session, "SELECT count(*)::int FROM whatsapp_link_codes WHERE user_id = :u", u=seeded["user_id"]) == 0

  async def test_leaves_another_users_whatsapp_data_untouched(self, session: AsyncSession) -> None:
    erased = await seed_linked_user(session)
    bystander = await seed_linked_user(session)

    await erase(session, erased["user_id"])

    link = (await session.execute(text("SELECT revoked_at, phone_enc FROM whatsapp_phone_links WHERE id = :id"), {"id": bystander["link_id"]})).one()
    assert link.revoked_at is None
    assert link.phone_enc == "deadbeefcafe"

    body = await scalar(session, "SELECT body_text FROM whatsapp_messages WHERE id = :id", id=bystander["message_id"])
    assert body == "lunch med Anna"
