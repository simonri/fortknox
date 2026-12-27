"""Bokslutsbilagor: the pärm of one räkenskapsår (port of src/lib/reports/bokslutsbilagor.ts, bokslutsbilagor-types.ts and
bokslutsbilagor-pdf-template.tsx).

One bilaga per balance account as of the balansdag: the booked balance and how it moved, what it was reconciled against, who
signed it and when, and the underlag files with their hashes. The checklist is the first page."""

from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.closing import service as closing
from api.common.composition.closing_reconciliation import CLOSING_RECONCILIATION
from api.common.composition.reconciliation_signoffs import RECONCILIATION_SIGNOFFS
from api.common.invariants.org_number import format_org_number_display
from api.common.pdf.number_text import pdf_amount
from api.common.pdf.render import render_pdf
from api.invoices.rows import select_one
from api.money import round_ore
from api.reports.behandlingshistorik import format_stockholm_timestamp
from api.reports.repository import ReportRepository
from api.reports.reskontra_pdf import TEMPLATES_DIR

log = structlog.get_logger("reports/bokslutsbilagor")

_KIND_ORDER = {"bank": 0, "skattekonto": 1, "manual": 2}
_SIGNOFF_KEYS = ("id", "through_date", "external_balance", "ledger_balance", "unexplained_difference", "note", "signed_by", "signed_at")
_ATTACHMENT_KEYS = ("id", "through_date", "file_name", "mime_type", "size_bytes", "sha256", "note", "uploaded_at", "removed_at", "removed_reason")

ResolveUserLabels = Callable[[list[str]], Awaitable[Mapping[str, str]]]


async def _already_read(accounts: Sequence[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
  """The account list as the read the checklist awaits."""
  return accounts


async def generate_bokslutsbilagor(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: str,
  *,
  user_id: UUID | str | None = None,
  resolve_user_labels: ResolveUserLabels | None = None,
  app_version: str | None = None,
) -> dict[str, Any] | None:
  """generateBokslutsbilagor: the BokslutsbilagorReport, None when the period is not this company's. Without a user the checklist
  skips the items it derives from the readiness report (an archive run has none); without a resolver a person is their id."""
  period = await ReportRepository(session).fiscal_period(company_id, period_id)
  if period is None:
    return None
  company = await select_one(session, "SELECT name, org_number FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(company_id)}) or {}
  balansdag = period["period_end"]

  # One balance snapshot and one account list serve the pärm, the list's manual accounts and the checklist's own states.
  snapshot = await _or_warn(session, "balance snapshot failed", None, CLOSING_RECONCILIATION.balance_sheet_snapshot, session, company_id, balansdag)
  accounts = await CLOSING_RECONCILIATION.list_accounts(
    session, company_id, today=balansdag, window_from=period["period_start"], window_to=balansdag, balance_sheet=snapshot
  )
  on_balansdag = await _or_warn(session, "balansdag sign-off read failed", {}, _signoffs_on, session, company_id, balansdag)
  latest = await _or_warn(session, "latest sign-off read failed", {}, RECONCILIATION_SIGNOFFS.latest, session, company_id)
  in_range = CLOSING_RECONCILIATION.attachment_rows_in_range
  attachments = await _or_warn(session, "attachment read failed", [], in_range, session, company_id, period["period_start"], balansdag, include_removed=True)
  readiness = {} if user_id else {"readiness": None}
  checklist = await closing.build_bokslut_checklist(session, company_id, user_id or "", period_id, accounts=_already_read(accounts), **readiness) or {}
  items = checklist.get("items", [])

  specifications: Mapping[str, Any] = {}
  if snapshot is not None:
    providers = CLOSING_RECONCILIATION.specification_providers
    wanted = {a["account_number"] for a in accounts if a["kind"] == "manual" and a["account_number"] in providers}
    specifications = await CLOSING_RECONCILIATION.specification_amounts(session, company_id, snapshot, wanted)

  people = {s["signed_by"] for signoffs in (on_balansdag, latest) for s in signoffs.values() if s}
  people |= {a["uploaded_by"] for a in attachments} | {i["done_by"] for i in items if i["done_by"]}
  labels: Mapping[str, str] = {}
  if resolve_user_labels and people:
    labels = await _or_warn(session, "user label resolution failed", {}, resolve_user_labels, sorted(people))

  attachments_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
  for row in attachments:
    by = row["uploaded_by"]
    attachments_by_key[row["account_key"]].append({**{key: row[key] for key in _ATTACHMENT_KEYS}, "uploaded_by_label": labels.get(by, by)})

  def bilaga(account: Mapping[str, Any]) -> dict[str, Any]:
    key, number = account["account_key"], account["account_number"]
    row = (snapshot.rows.get(number) if snapshot is not None else None) or {}
    specification = specifications.get(number) if account["kind"] == "manual" else None
    on_day = on_balansdag.get(key)
    chosen = on_day or latest.get(key)
    # The outside side: the system's specification for the reskontra accounts, else what the balansdag sign-off recorded.
    external = specification["amount"] if specification else on_day["external_balance"] if on_day else None
    closing_balance = row["closing_balance"] if row else on_day["ledger_balance"] if on_day else None
    label_sv, label_en = _external_labels(account, specified=specification is not None)
    return {
      "account_key": key,
      "kind": account["kind"],
      "account_number": number,
      "name": account["name"],
      "opening_balance": row.get("opening_balance"),
      "movement": row.get("movement"),
      "closing_balance": closing_balance,
      "external_label_sv": label_sv,
      "external_label_en": label_en,
      "external_balance": external,
      "difference": round_ore(closing_balance - external) if external is not None and closing_balance is not None else None,
      "signoff": {
        **{k: chosen[k] for k in _SIGNOFF_KEYS},
        "on_balansdag": chosen["through_date"] == balansdag,
        "signed_by_label": labels.get(chosen["signed_by"], chosen["signed_by"]),
      }
      if chosen
      else None,
      "attachments": attachments_by_key.get(key, []),
    }

  bilagor = [bilaga(a) for a in sorted(accounts, key=lambda a: (_KIND_ORDER[a["kind"]], a["account_number"]))]
  signed = [b["signoff"]["on_balansdag"] for b in bilagor if b["signoff"]]
  return {
    "company": {"name": company.get("name") or "", "org_number": company.get("org_number")},
    "period": {"id": period["id"], "name": period["name"], "start": period["period_start"], "end": balansdag},
    "generated_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    "app_version": app_version,
    "checklist": {
      "items": [
        {
          **{key: i[key] for key in ("key", "group", "label_sv", "label_en", "done_at", "note")},
          "state": i["effective_state"],
          "done_by_label": labels.get(i["done_by"], i["done_by"]) if i["done_by"] else None,
        }
        for i in items
      ],
      "summary": checklist.get("summary") or {"total": 0, "done": 0, "not_applicable": 0, "open": 0},
    },
    "accounts": bilagor,
    "summary": {
      "accounts": len(bilagor),
      "signed_on_balansdag": signed.count(True),
      "signed_other_date": signed.count(False),
      "unsigned": len(bilagor) - len(signed),
      "attachments": sum(1 for a in attachments if not a["removed_at"]),
    },
  }


async def _or_warn(session: AsyncSession, message: str, fallback: Any, read: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
  """What `read` gives, or `fallback` with a warning: a part that cannot be read costs only that part."""
  try:
    async with session.begin_nested():
      return await read(*args, **kwargs)
  except Exception as error:
    log.warning(message, error=str(error))
    return fallback


def _external_labels(account: Mapping[str, Any], *, specified: bool) -> tuple[str, str]:
  if account["kind"] == "bank":
    return "Banken (saldo vid signering)", "The bank (balance at sign-off)"
  if account["kind"] == "skattekonto":
    return "Skatteverket (saldo vid signering)", "Skatteverket (balance at sign-off)"
  if specified:
    provider = CLOSING_RECONCILIATION.specification_providers[account["account_number"]]
    return provider["label_sv"], provider["label_en"]
  return "Saldo enligt underlag (angivet vid signering)", "Balance per supporting documents (stated at sign-off)"


async def _signoffs_on(session: AsyncSession, company_id: UUID | str, through_date: str) -> dict[str, dict[str, Any]]:
  """The active sign-offs through exactly the balansdag, by account key."""
  rows = await session.execute(
    text("""
      SELECT id, account_key, through_date, external_balance, ledger_balance, unexplained_difference, note, signed_by, signed_at, reopened_at, reopened_by,
             reopen_reason
      FROM account_reconciliations
      WHERE company_id = CAST(:c AS uuid) AND through_date = CAST(CAST(:d AS text) AS date) AND reopened_at IS NULL
    """),
    {"c": str(company_id), "d": through_date},
  )
  signoffs = [RECONCILIATION_SIGNOFFS.from_row(pg_row(row)) for row in rows.mappings()]
  return {signoff["account_key"]: signoff for signoff in signoffs}


# ── PDF ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_STATE_LABELS = {"done": "[x] Klart", "not_applicable": "[-] Ej tillämpl.", "open": "[ ] Öppet"}
_GROUP_LABELS = {
  "avstamning": "Avstämningar",
  "periodisering": "Periodiseringar",
  "vardering": "Värdering",
  "dispositioner": "Dispositioner och skatt",
  "kontroll": "Kontroller",
  "rapportering": "Rapportering",
}


_PDF_TEXT = str.maketrans({"→": "->", "−": "-", "\u00a0": " ", "\u202f": " ", "\u2009": " "})


def pdf_text(value: str) -> str:
  """pdfText of the bokslutsbilagor's template: unlike the behandlingshistorik's, it also makes the narrow and hard spaces plain."""
  return value.translate(_PDF_TEXT)


def _note(value: str | None) -> str:
  return f" ({pdf_text(value)})" if value else ""


def _signoff_line(signoff: Mapping[str, Any] | None, balansdag: str) -> str:
  if not signoff:
    return "Ej signerad."
  by = f"{signoff['through_date']} av {signoff['signed_by_label']} ({format_stockholm_timestamp(signoff['signed_at'])})"
  line = f"Signerad per {by}" if signoff["on_balansdag"] else f"Senast signerad t.o.m. {by}, inte per balansdagen {balansdag}"
  return f"{line}: {signoff['note']}" if signoff["note"] else line


def _file_rows(attachments: Sequence[Mapping[str, Any]], balansdag: str) -> list[dict[str, Any]]:
  """The active files, then the removed ones, which stay in the archive."""
  active = [
    {
      "name": f"{pdf_text(a['file_name'])}{_note(a['note'])}{'' if a['through_date'] == balansdag else ' per ' + a['through_date']}",
      "meta": f"sha256 {a['sha256'][:16]} · {format_stockholm_timestamp(a['uploaded_at'])}",
      "removed": False,
    }
    for a in attachments
    if not a["removed_at"]
  ]
  removed = [
    {"name": f"Borttagen: {pdf_text(a['file_name'])}{_note(a['removed_reason'])}", "meta": format_stockholm_timestamp(a["removed_at"]), "removed": True}
    for a in attachments
    if a["removed_at"]
  ]
  return [*active, *removed]


def bokslutsbilagor_pdf_context(report: Mapping[str, Any]) -> dict[str, Any]:
  balansdag = report["period"]["end"]
  groups: dict[str, list[dict[str, str]]] = defaultdict(list)
  for item in report["checklist"]["items"]:
    groups[_GROUP_LABELS.get(item["group"], item["group"])].append(
      {
        "state": _STATE_LABELS[item["state"]],
        "label": f"{pdf_text(item['label_sv'])}{_note(item['note'])}",
        "who": f"{pdf_text(item['done_by_label'] or '')} {format_stockholm_timestamp(item['done_at'])}".strip() if item["done_at"] else "",
      }
    )
  org_number = report["company"]["org_number"]
  amounts = (
    ("Ingående balans", "opening_balance"),
    ("Förändring", "movement"),
    ("Utgående balans", "closing_balance"),
    ("Enligt underlag", "external_balance"),
    ("Differens", "difference"),
  )
  return {
    "title": f"Bokslutsbilagor {report['period']['name']}",
    "author": report["company"]["name"],
    "company": {"name": pdf_text(report["company"]["name"]), "org_number": format_org_number_display(org_number) if org_number else ""},
    "period": report["period"],
    "generated": format_stockholm_timestamp(report["generated_at"]),
    "app_version": report["app_version"] or "okänd",
    "summary": report["summary"],
    "checklist": report["checklist"]["summary"],
    "groups": groups,
    "accounts": [
      {
        **account,
        "name": pdf_text(account["name"]),
        "external_label_sv": pdf_text(account["external_label_sv"]),
        "amounts": [(label, "-" if account[key] is None else pdf_amount(account[key])) for label, key in amounts],
        "signoff": pdf_text(_signoff_line(account["signoff"], balansdag)),
        "has_files": any(not a["removed_at"] for a in account["attachments"]),
        "files": _file_rows(account["attachments"], balansdag),
      }
      for account in report["accounts"]
    ],
  }


async def render_bokslutsbilagor_pdf(report: Mapping[str, Any]) -> bytes:
  return await render_pdf("reports/bokslutsbilagor.html", bokslutsbilagor_pdf_context(report), [TEMPLATES_DIR])
