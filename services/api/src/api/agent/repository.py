"""The assistant's stored conversations, memory and profile. Accounted looked a conversation or a memory row up by its own id,
whatever the active company is (a person opens their own threads in any company they belong to), so these statements are
plain SQL that name the user or the company themselves."""

import json
from collections.abc import Sequence
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.context.remembered_facts import GIVEN_FACTS, NOT_REPLACED_FACTS, RELEVANCE_SCORE
from api.models.agent import AgentMessage
from api.reconciliation import db

_CONVERSATION: Final = "id, intent_id, context_ref, title, pinned, archived, last_message_at"

_MEMORY: Final = f"id, kind, content, source, source_ref, {RELEVANCE_SCORE}, is_pinned, is_active, last_accessed_at, created_at, updated_at"
_MEMORY_WITH_WRITER: Final = f"{_MEMORY}, created_by_user_id, client"


async def member_role(session: AsyncSession, company_id: UUID | str, user_id: UUID) -> str | None:
  """The user's role in the company, or None when they are not a member of it."""
  found = await session.execute(
    text("SELECT role FROM company_members WHERE company_id = CAST(:company_id AS uuid) AND user_id = :user_id"),
    {"company_id": str(company_id), "user_id": user_id},
  )
  return found.scalar_one_or_none()


async def list_conversations(
  session: AsyncSession, *, company_id: UUID, user_id: UUID, archived: bool, pinned_only: bool, intent_id: str | None, search: str, limit: int
) -> list[dict[str, Any]]:
  """Pinned first, then the latest message. One member never sees another's conversations."""
  where = ["company_id = :company_id", "user_id = :user_id", "archived = :archived"]
  params: dict[str, Any] = {"company_id": company_id, "user_id": user_id, "archived": archived, "limit": limit}
  if pinned_only:
    where.append("pinned")
  if intent_id:
    where.append("intent_id = :intent_id")
    params["intent_id"] = intent_id
  if search:
    where.append("(title ILIKE :search OR context_ref ILIKE :search)")
    # PostgREST's ilike reads `*` as the `%` wildcard.
    params["search"] = "%" + search.replace("%", "\\%").replace("_", "\\_").replace("*", "%") + "%"
  return await db.rows(
    session,
    f"""
    SELECT {_CONVERSATION}, last_message_preview, created_at FROM agent_conversations WHERE {" AND ".join(where)}
     ORDER BY pinned DESC, last_message_at DESC NULLS LAST LIMIT :limit
    """,
    params,
  )


async def own_conversation(session: AsyncSession, conversation_id: str, user_id: UUID) -> dict[str, Any] | None:
  """The user's own conversation, in any company."""
  return await db.one(
    session,
    f"SELECT {_CONVERSATION}, company_id, user_id, created_at FROM agent_conversations WHERE id = CAST(:id AS uuid) AND user_id = :user_id",
    {"id": conversation_id, "user_id": user_id},
  )


async def conversation_messages(session: AsyncSession, conversation_id: str) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    "SELECT id, role, content, tool_use_id, hidden, created_at FROM agent_messages WHERE conversation_id = CAST(:id AS uuid) ORDER BY created_at",
    {"id": conversation_id},
  )


async def staged_operations(session: AsyncSession, company_id: str, conversation_id: str) -> list[dict[str, Any]]:
  """Proposals the conversation staged that nobody has answered yet. With their params, which /chat/[id] read and the
  sheet's route did not: both read them here."""
  return await db.rows(
    session,
    """
    SELECT id, operation_number, operation_type, title, risk_level, preview_data, params, created_at FROM pending_operations
     WHERE company_id = CAST(:company_id AS uuid) AND status = 'pending' AND agent_metadata->>'conversation_id' = :id
     ORDER BY created_at
    """,
    {"company_id": company_id, "id": conversation_id},
  )


async def update_conversation(
  session: AsyncSession, conversation_id: str, user_id: UUID, *, pinned: bool | None, archived: bool | None, title: str | None
) -> dict[str, Any] | None:
  """The user's own conversation with the given values changed (None keeps one), or None when it is not there."""
  return await db.one(
    session,
    f"""
    UPDATE agent_conversations
       SET pinned = COALESCE(:pinned, pinned), archived = COALESCE(:archived, archived), title = COALESCE(:title, title)
     WHERE id = CAST(:id AS uuid) AND user_id = :user_id
    RETURNING {_CONVERSATION}, created_at, company_id
    """,
    {"id": conversation_id, "user_id": user_id, "pinned": pinned, "archived": archived, "title": title},
  )


async def list_memory(session: AsyncSession, company_id: UUID, *, include_dismissed: bool, given: bool, kind: str | None, limit: int) -> list[dict[str, Any]]:
  where = ["company_id = :company_id"]
  if given:
    where.append(NOT_REPLACED_FACTS if include_dismissed else GIVEN_FACTS)
  elif not include_dismissed:
    where.append("is_active")
  params: dict[str, Any] = {"company_id": company_id, "limit": limit}
  if kind:
    where.append("kind = :kind")
    params["kind"] = kind
  return await db.rows(
    session,
    f"""
    SELECT {_MEMORY_WITH_WRITER} FROM agent_memory WHERE {" AND ".join(where)}
     ORDER BY is_active DESC, is_pinned DESC, relevance_score DESC, last_accessed_at DESC NULLS LAST, created_at DESC LIMIT :limit
    """,
    params,
  )


async def count_active_memory(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM agent_memory WHERE company_id = :c AND is_active"), {"c": company_id})).scalar_one()


async def ranked_memory(session: AsyncSession, company_id: UUID, cap: int) -> list[dict[str, str]]:
  """The facts a first turn's prompt is given, the most relevant first."""
  rows = await db.rows(
    session,
    """
    SELECT content, kind FROM agent_memory WHERE company_id = :company_id AND is_active
     ORDER BY relevance_score DESC, last_accessed_at DESC NULLS LAST LIMIT :cap
    """,
    {"company_id": company_id, "cap": cap},
  )
  return [{"content": row["content"], "kind": row["kind"]} for row in rows]


async def turn_memory(session: AsyncSession, company_id: UUID, cap: int) -> list[dict[str, str]]:
  """{id, content, kind} of the facts in a turn's system prompt: the pinned first, then the most relevant."""
  return await db.rows(
    session,
    """
    SELECT id, content, kind FROM agent_memory WHERE company_id = :company_id AND is_active
     ORDER BY is_pinned DESC, relevance_score DESC, last_accessed_at DESC NULLS LAST LIMIT :cap
    """,
    {"company_id": company_id, "cap": cap},
  )


async def touch_memory(session: AsyncSession, company_id: UUID, memory_ids: list[str]) -> None:
  """Marks the facts a turn was given as just used: what ranks them next time."""
  await session.execute(
    text("UPDATE agent_memory SET last_accessed_at = clock_timestamp() WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"),
    {"c": company_id, "ids": memory_ids},
  )


async def vat_status(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  found = await db.one(session, "SELECT vat_registered, vat_number FROM company_settings WHERE company_id = :c", {"c": company_id})
  return {"vat_registered": bool(found["vat_registered"]), "vat_number": found["vat_number"]} if found else None


async def newest_messages(session: AsyncSession, conversation_id: str, cap: int) -> list[dict[str, Any]]:
  """{role, content}, newest first. The id makes the cutoff among rows of one instant the same on every read."""
  return await db.rows(
    session,
    "SELECT role, content FROM agent_messages WHERE conversation_id = CAST(:id AS uuid) ORDER BY created_at DESC, id DESC LIMIT :cap",
    {"id": conversation_id, "cap": cap},
  )


async def insert_message(session: AsyncSession, conversation_id: str, role: str, content: list[dict[str, Any]], *, hidden: bool) -> None:
  await session.execute(
    insert(AgentMessage).values(conversation_id=UUID(conversation_id), role=role, content=content, hidden=hidden, created_at=func.clock_timestamp())
  )


async def roll_conversation_forward(session: AsyncSession, conversation_id: str, preview: str | None) -> None:
  await session.execute(
    text("UPDATE agent_conversations SET last_message_at = clock_timestamp(), last_message_preview = :preview WHERE id = CAST(:id AS uuid)"),
    {"id": conversation_id, "preview": preview},
  )


async def stamp_operation(session: AsyncSession, company_id: UUID, operation_id: str, metadata: dict[str, Any]) -> None:
  await session.execute(
    text("UPDATE pending_operations SET agent_metadata = CAST(:metadata AS jsonb) WHERE id = CAST(:id AS uuid) AND company_id = :c"),
    {"id": operation_id, "c": company_id, "metadata": json.dumps(metadata)},
  )


async def insert_memory(session: AsyncSession, values: dict[str, Any]) -> dict[str, Any]:
  """`values`: company_id, kind, content, source, source_ref, relevance_score and created_by_user_id."""
  columns = ", ".join(values)
  row = await db.one(
    session, f"INSERT INTO agent_memory ({columns}, is_active) VALUES ({', '.join(f':{c}' for c in values)}, true) RETURNING {_MEMORY_WITH_WRITER}", values
  )
  if row is None:
    raise RuntimeError("agent_memory returned no row")
  return row


async def memory_company(session: AsyncSession, memory_id: str) -> str | None:
  found = await db.one(session, "SELECT company_id FROM agent_memory WHERE id = CAST(:id AS uuid)", {"id": memory_id})
  return found["company_id"] if found else None


async def update_memory(
  session: AsyncSession, memory_id: str, company_id: str, *, content: str | None, is_pinned: bool | None, is_active: bool | None
) -> dict[str, Any] | None:
  """The memory with the given values changed (None keeps one), or None when it is not there."""
  return await db.one(
    session,
    f"""
    UPDATE agent_memory
       SET content = COALESCE(:content, content), is_pinned = COALESCE(:is_pinned, is_pinned), is_active = COALESCE(:is_active, is_active)
     WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)
    RETURNING {_MEMORY}
    """,
    {"id": memory_id, "company_id": company_id, "content": content, "is_pinned": is_pinned, "is_active": is_active},
  )


async def profile_summary(session: AsyncSession, company_id: UUID) -> str | None:
  return (await session.execute(text("SELECT profile_summary FROM agent_profiles WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()


async def atom_index(session: AsyncSession) -> list[dict[str, Any]]:
  """{id, title, description} of the active skills; their references are not listed."""
  return await db.rows(session, "SELECT id, title, description FROM agent_atom_registry WHERE is_active AND parent_atom_id IS NULL ORDER BY id")


async def atom_bodies(session: AsyncSession, ids: list[str]) -> dict[str, str]:
  """The texts of the active atoms among `ids` that have one."""
  found = await db.rows(session, "SELECT id, body FROM agent_atom_registry WHERE id = ANY(:ids) AND is_active AND body <> ''", {"ids": ids})
  return {row["id"]: row["body"] for row in found}


async def company_atoms(session: AsyncSession, company_id: UUID) -> tuple[list[str], list[str]]:
  """The vertical and the modifier atoms chosen for the company."""
  found = await db.one(session, "SELECT vertical_atoms, modifier_atoms FROM agent_profiles WHERE company_id = :c", {"c": company_id})
  return (found["vertical_atoms"], found["modifier_atoms"]) if found else ([], [])


async def turn_names(session: AsyncSession, company_id: UUID, user_id: UUID) -> tuple[str, str | None]:
  """The company's name and the user's first name, for the system prompt."""
  row = (
    await session.execute(
      text("SELECT (SELECT name FROM companies WHERE id = :c) AS company, (SELECT full_name FROM profiles WHERE id = :u) AS person"),
      {"c": company_id, "u": user_id},
    )
  ).one()
  return row.company or "", row.person.split(" ")[0] if row.person is not None else None


async def skill(session: AsyncSession, slug: str) -> dict[str, Any] | None:
  """One atom with its body, when it is shown to users. The registry is global product content, not tenant data."""
  return await db.one(session, "SELECT id, title, body FROM agent_atom_registry WHERE id = :slug AND is_active AND mcp_exposed", {"slug": slug})


async def list_skills(session: AsyncSession) -> list[dict[str, Any]]:
  """Every visible top-level atom, without its body; a reference is internal to its pack."""
  return await db.rows(
    session,
    "SELECT id, tier, title, description FROM agent_atom_registry WHERE is_active AND mcp_exposed AND parent_atom_id IS NULL ORDER BY tier, title",
  )


async def profile_atoms(session: AsyncSession, company_id: UUID) -> set[str]:
  """The vertical and modifier atoms the composer chose for the company."""
  row = await db.one(session, "SELECT vertical_atoms || modifier_atoms AS atoms FROM agent_profiles WHERE company_id = :c", {"c": company_id})
  return set(row["atoms"]) if row else set()


async def transaction_to_read(session: AsyncSession, company_id: str, transaction_id: str) -> dict[str, Any] | None:
  return await db.one(
    session,
    """
    SELECT id, merchant_name, description, original_description, amount, date, currency, category, is_business, document_id
      FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)
    """,
    {"id": transaction_id, "company_id": company_id},
  )


async def company_tax_facts(session: AsyncSession, company_id: str) -> tuple[str | None, bool]:
  """The company's stored legal form and whether it is registered for moms."""
  row = (
    await session.execute(
      text("""
        SELECT (SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)) AS entity_type,
               (SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)) AS vat_registered
      """),
      {"c": company_id},
    )
  ).one()
  return row.entity_type, bool(row.vat_registered)


async def dismiss_notice(session: AsyncSession, company_id: UUID, user_id: UUID, notice_id: str) -> None:
  await session.execute(
    text("""
      INSERT INTO notice_dismissals (company_id, user_id, notice_id, dismissed_at) VALUES (:company_id, :user_id, :notice_id, now())
      ON CONFLICT (company_id, user_id, notice_id) DO UPDATE SET dismissed_at = excluded.dismissed_at
    """),
    {"company_id": company_id, "user_id": user_id, "notice_id": notice_id},
  )


async def dismissed_notice_ids(session: AsyncSession, company_id: UUID, user_id: UUID) -> set[str]:
  """The notice ids this user has dismissed in this company."""
  rows = await session.execute(
    text("SELECT notice_id FROM notice_dismissals WHERE company_id = :company_id AND user_id = :user_id"), {"company_id": company_id, "user_id": user_id}
  )
  return set(rows.scalars())


async def delete_notice_dismissals(session: AsyncSession, company_id: UUID, user_id: UUID, notice_ids: Sequence[str]) -> None:
  await session.execute(
    text("DELETE FROM notice_dismissals WHERE company_id = :company_id AND user_id = :user_id AND notice_id = ANY(:notice_ids)"),
    {"company_id": company_id, "user_id": user_id, "notice_ids": list(notice_ids)},
  )


async def pending_operation(session: AsyncSession, company_id: UUID, operation_id: str) -> dict[str, Any] | None:
  return await db.one(
    session,
    "SELECT * FROM pending_operations WHERE id = CAST(:id AS uuid) AND company_id = :company_id",
    {"id": operation_id, "company_id": company_id},
  )


async def pending_operations_by_id(session: AsyncSession, company_id: UUID, ids: list[str]) -> dict[str, dict[str, Any]]:
  rows = await db.rows(
    session,
    "SELECT * FROM pending_operations WHERE id = ANY (CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = :company_id",
    {"ids": ids, "company_id": company_id},
  )
  return {row["id"]: row for row in rows}


async def pending_operation_statuses(session: AsyncSession, company_id: UUID, ids: list[str]) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    "SELECT id, status FROM pending_operations WHERE id = ANY (CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = :company_id",
    {"ids": ids, "company_id": company_id},
  )


async def list_pending_operations(
  session: AsyncSession, company_id: UUID, statuses: list[str], *, by_resolution: bool, ascending: bool, limit: int, offset: int
) -> list[dict[str, Any]]:
  """One page. Offset paging needs a total order: a bulk reject or a stuck-commit sweep stamps one resolved_at on the whole
  batch, and rows tied on it could repeat or vanish between pages, so the id breaks the tie."""
  column, direction = "resolved_at" if by_resolution else "created_at", "ASC" if ascending else "DESC"
  return await db.rows(
    session,
    f"""
    SELECT * FROM pending_operations WHERE company_id = :company_id AND status = ANY (:statuses)
     ORDER BY {column} {direction} NULLS LAST, id {direction} LIMIT :limit OFFSET :offset
    """,
    {"company_id": company_id, "statuses": statuses, "limit": limit, "offset": offset},
  )


async def count_pending_operations(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  """How many operations the company has per stored status; a status nothing has is absent."""
  rows = await db.rows(
    session, "SELECT status, count(*) AS count FROM pending_operations WHERE company_id = :company_id GROUP BY status", {"company_id": company_id}
  )
  return {row["status"]: row["count"] for row in rows}
