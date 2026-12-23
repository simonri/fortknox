"""The skattekonto check: Skatteverket's saldo against the booked balance of the company's skattekonto account (1630, or
2012 for an enskild firma that runs it in eget kapital), at the instant the saldo was fetched (port of
src/lib/unexplained/checks/skattekonto.ts).

Both figures and the bridge between them are the skattekonto reconciliation's own
(get_skattekonto_reconciliation_status, the Avstämning page and gnubok_get_reconciliation_status): difference = saldo
minus booked, and the bridge names the Skatteverket events missing from the books, the verifikat Skatteverket does not
know, ignored events and the opening difference. What the bridge leaves is the reconciliation's own
unexplained_difference, which is 0,00 whenever its data is consistent.

Basis: the closing balance on 1630 is compared with the saldo on the skattekontoutdrag and they must be equal
(swedish-daily-bookkeeping, skattekonto-and-owner; swedish-year-end-closing Phase 1: 1630 against the Skatteverket
kontoutdrag).
"""

# ruff: noqa: E501 - the user-visible and agent-visible sentences are kept on one line, verbatim from the TS

from datetime import datetime
from decimal import Decimal
from typing import Any

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import to_iso_date
from api.common.handles import to_handle
from api.money import round_ore
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.reconciliation.unexplained.shared import cannot_check, kronor, sort_items, source_failed, status_for, sum_ore
from api.reconciliation.unexplained.types import (
  CheckBreakdown,
  CheckContext,
  CheckDefinition,
  CheckItem,
  CheckPart,
  CheckRun,
  CheckSide,
  CheckSource,
  CheckSubject,
)
from api.reports.measures.explain import ties_out

TOLERANCE = Decimal("0.005")

SKV_SOURCE: CheckSource = {
  "report": "Skatteverkets saldo på skattekontot (senaste hämtningen)",
  "v1_path": "/reconciliation/accounts/skattekonto",
  "mcp_tool": "gnubok_get_reconciliation_status",
  "screen": "/skattekonto",
}

LEDGER_SOURCE: CheckSource = {
  "report": "Huvudbok, skattekontots konto (BAS 1630, eller 2012 för en enskild firma som valt det) per hämtningsdagen",
  "v1_path": "/reconciliation/accounts/skattekonto",
  "mcp_tool": "gnubok_get_reconciliation_status",
  "screen": "/reconciliation",
}

# The bridge lines that explain the difference: every line but the two balances.
EXPLAINING_LINES = frozenset({"unmatched_external", "unmatched_ledger", "ignored", "opening_difference"})


def _sides_of(status: dict[str, Any]) -> list[CheckSide]:
  account = status["account_number"]
  return [
    {
      "key": "skatteverket",
      "label_sv": "Saldo hos Skatteverket",
      "label_en": "Balance at Skatteverket",
      "amount": status["external_balance"],
      "source": SKV_SOURCE,
    },
    {
      "key": "ledger",
      "label_sv": f"Bokfört på {account}",
      "label_en": f"Booked on {account}",
      "amount": status["ledger_balance"],
      "source": LEDGER_SOURCE,
    },
  ]


async def _run(ctx: CheckContext) -> list[CheckRun[SkattekontoReconciliationResult]]:
  subject: CheckSubject = {"kind": "company"}
  try:
    async with ctx.session.begin_nested():
      result = await skattekonto.get_skattekonto_reconciliation_status(ctx.session, ctx.company_id, today=ctx.today)
  except Exception as err:
    return [cannot_check(subject, ctx.today, source_failed("skattekonto_vs_skatteverket", "Skattekontots avstämning", err))]
  if result is None:
    return [
      cannot_check(
        subject,
        ctx.today,
        {
          "code": "SKATTEKONTO_NOT_CONNECTED",
          "message_sv": "Skattekontot är inte kopplat och inga rader från skattekontot finns, så Skatteverkets saldo kan inte jämföras med bokföringen. Koppla Skatteverket eller importera skattekontoutdraget.",
          "message_en": "The skattekonto is not connected and holds no rows, so Skatteverket's balance cannot be compared with the books. Connect Skatteverket or import the skattekonto statement.",
        },
      )
    ]
  status = result.status
  details = status.get("skattekonto") or {}
  fetched_at: str | None = details.get("fetched_at")
  as_of = to_iso_date(datetime.fromisoformat(fetched_at)) if fetched_at else ctx.today
  # Rows but no connection: the saldo fetched before a disconnect is no reading to compare with (crm#1701), and "never
  # fetched" would be untrue.
  if details.get("saldo_missing_reason") == "not_connected":
    return [
      cannot_check(
        subject,
        as_of,
        {
          "code": "SKATTEKONTO_NOT_CONNECTED",
          "message_sv": "Skatteverket är inte anslutet för bolaget, så det finns inget saldo från Skatteverket att jämföra skattekontot i bokföringen med. Anslut Skatteverket under Inställningar → Kopplingar → Skatteverket så hämtas saldot.",
          "message_en": "Skatteverket is not connected for the company, so there is no balance from Skatteverket to compare the skattekonto in the books with. Connect Skatteverket under Settings → Connections → Skatteverket to fetch it.",
        },
        _sides_of(status),
      )
    ]
  if status["external_balance"] is None or not fetched_at:
    return [
      cannot_check(
        subject,
        as_of,
        {
          "code": "NO_SKATTEVERKET_BALANCE",
          "message_sv": "Skatteverkets saldo har aldrig hämtats, så skattekontot kan inte stämmas av. Hämta saldot via kopplingen till Skatteverket.",
          "message_en": "Skatteverket's balance has never been fetched, so the skattekonto cannot be reconciled. Fetch it through the Skatteverket connection.",
        },
        _sides_of(status),
      )
    ]
  if result.ledger_read_failed or status["difference"] is None:
    return [
      cannot_check(
        subject,
        as_of,
        {
          "code": "SOURCE_FAILED",
          "message_sv": "Bokföringen på skattekontots konto gick inte att läsa, så kontrollen kunde inte köras. Försök igen om en stund.",
          "message_en": "The ledger on the skattekonto account could not be read, so the check could not run. Try again shortly.",
          "retryable": True,
          "details": {"report": "Skattekontots avstämning"},
        },
        _sides_of(status),
      )
    ]
  difference = round_ore(status["difference"])
  outcome = status_for(difference, TOLERANCE)
  account = status["account_number"]
  missing = status["counts"]["unmatched_external"] + status["counts"]["proposed"]
  return [
    {
      "subject": subject,
      "status": outcome,
      "difference": difference,
      "as_of": as_of,
      "summary_sv": f"Skattekontot stämmer: {account} har samma saldo som Skatteverket {as_of}."
      if outcome == "ok"
      else f"Skatteverket visade {kronor(status['external_balance'])} {as_of} men {account} har {kronor(status['ledger_balance'] or 0)} bokfört: differens {kronor(difference)}.",
      "sides": _sides_of(status),
      "refusal": None,
      "facts": {
        "account_number": account,
        "saldo_fetched_at": fetched_at,
        "stale": status["stale"],
        **({"events_missing_in_books": missing} if missing > 0 else {}),
      },
      "source": result,
    }
  ]


def _item_of(item: dict[str, Any], part: str) -> CheckItem:
  external = item["side"] == "external"
  # An event on Skatteverket's side moves the saldo, a verifikat moves the books: the saldo minus the books.
  out: CheckItem = {
    "part": part,
    "item_type": "skattekonto_transaction" if external else "journal_line",
    "handle": None if external else to_handle("journal_entry", item["item_id"]),
    "date": item["date"],
    "label": item["description"] if external else f"{format_voucher(item)} {item['description']}".strip(),
    "amount": round_ore(item["amount"] if external else -item["amount"]),
    "currency": item["currency"],
  }
  if external:
    out["skattekonto_transaction_id"] = item["item_id"]
  else:
    out["journal_entry_id"] = item["item_id"]
  return out


async def _explain(ctx: CheckContext, run: CheckRun[SkattekontoReconciliationResult]) -> CheckBreakdown:
  result, difference = run["source"], run["difference"]
  if result is None or difference is None:
    return {"parts": [], "items": [], "residual": None, "reconciles": False}
  parts: list[CheckPart] = [
    {
      "key": line["key"],
      "label_sv": line["label_sv"],
      "label_en": line["label_en"],
      # The bridge walks from the saldo down to the books; the difference is the saldo minus the books.
      "amount": round_ore(-line["amount"]),
      "count": line["count"] or 0,
    }
    for line in result.status["bridge"]
    if line["key"] in EXPLAINING_LINES
  ]
  items = await sort_items(
    ctx,
    [
      *(_item_of(i, "unmatched_external") for i in result.items["unmatched_external"]),
      *(_item_of(i, "unmatched_external") for i in result.items["proposed"]),
      *(_item_of(i, "unmatched_ledger") for i in result.items["unmatched_ledger"]),
      *(_item_of(i, "ignored") for i in result.items["ignored"]),
    ],
  )
  explained = sum_ore(p["amount"] for p in parts)
  unexplained = result.status["unexplained_difference"]
  residual = unexplained if unexplained is not None else round_ore(difference - explained)
  reconciles = ties_out(explained, difference, len(parts) + 1)
  notes: list[str] = []
  if result.items_truncated:
    notes.append(f"Item lists capped at 500 per bucket: {', '.join(result.items_truncated)}.")
  if result.status["stale"]:
    notes.append("The saldo is more than a week old: fetch it again before acting on a small difference.")
  if not reconciles:
    notes.append(
      "The reconciliation's unexplained_difference is not zero: a link to a verifikat without a line on the account, or a read that disagrees with the trial balance. gnubok_get_reconciliation_status with account_key skattekonto shows it."
    )
  breakdown: CheckBreakdown = {"parts": parts, "items": items, "residual": residual, "reconciles": reconciles}
  if notes:
    breakdown["note"] = " ".join(notes)
  return breakdown


SKATTEKONTO_VS_SKATTEVERKET: CheckDefinition[SkattekontoReconciliationResult] = CheckDefinition(
  id="skattekonto_vs_skatteverket",
  name_sv="Skattekontot mot Skatteverkets saldo",
  name_en="Skattekonto account against Skatteverket's balance",
  definition="Skatteverket's saldo on the company's skattekonto at the last fetch minus the booked balance of the company's skattekonto account (BAS 1630, or 2012 for an enskild firma that chose eget kapital) at the end of the day of that fetch, floored at the latest ingående balans: exactly the difference of the skattekonto reconciliation (Avstämning, gnubok_get_reconciliation_status). Zero means every event on the skattekonto is booked and nothing else is. Needs the Skatteverket connection or an imported statement and a fetched saldo.",
  definition_sv="Skatteverkets saldo på skattekontot vid senaste hämtningen minus bokfört saldo på skattekontots konto (BAS 1630, eller 2012 för en enskild firma) vid slutet av hämtningsdagen: samma differens som avstämningen av skattekontot. Noll betyder att varje händelse på skattekontot är bokförd och inget annat. Kräver kopplingen till Skatteverket eller ett importerat utdrag, och ett hämtat saldo.",
  basis="The closing balance on 1630 is compared with the saldo on the skattekontoutdrag; they must be equal (swedish-daily-bookkeeping, skattekonto-and-owner). 1630 is reconciled against the Skatteverket kontoutdrag in Phase 1 of the bokslut (swedish-year-end-closing).",
  unit="SEK",
  tolerance=TOLERANCE,
  subject_kind="company",
  compares=(SKV_SOURCE, LEDGER_SOURCE),
  next_action={
    "message_sv": "Bokför eller koppla händelserna från Skatteverket som saknas i bokföringen, och granska verifikaten på skattekontot som Skatteverket inte känner till.",
    "tool": "gnubok_get_reconciliation_status",
    "arguments": {"account_key": "skattekonto"},
    "screen": "/skattekonto",
  },
  run=_run,
  explain=_explain,
)
