"""Receipt hunt (Kvittojakten) routes: ports of src/app/api/receipt-hunt/agent-handoff/route.ts and run/route.ts
(purchasing.api.01).

GET  /receipt-hunt/agent-handoff   whether the Kvittojakten button shows outside Hem: the user's connected AI clients
                                   and the Att göra row's own count of posted verifikat without underlag
POST /receipt-hunt/run             one bounded pass of the hunt that a person asked for, mailboxes included
"""

import time
import uuid
from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as agent_service
from api.ai.call_limit import with_ai_deadline
from api.auth import rate_limit_http
from api.common.route_context import RouteContext, with_route_context
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.expenses.receipt_hunt import hunt
from api.expenses.router import router
from api.onboarding import service as onboarding_service

# Purchases whose mailboxes are searched per press. Largest first, and on a real ledger the largest rows are the least
# likely to have a findable receipt, so a press that only reaches the top of the list finds nothing.
PURCHASES_PER_RUN = 25

# Mails read per press: the real cost bound.
MAILS_PER_RUN = 100

# Receipts fetched per press: the model reading the PDF is what binds (about 50 s a receipt).
RECEIPTS_PER_RUN = 3

# The TS route's maxDuration: the longest a pass may run, which the lease outlives.
MAX_DURATION_S = 300

# No model call of a press is still open past this point, counted from when the handler starts (api.ai.call_limit). A
# press reads its mails in batches one after another and one batch may take three minutes; a call cut here ends its
# batch, the batches after it are refused at once and what was read is kept. The minute after it is for the pairing.
MODEL_STOP_MS = 240_000

# Passes one company may run in a day: every pass may spend up to RECEIPTS_PER_RUN paid AI reads.
PASSES_PER_COMPANY_PER_DAY = 40

# One pass per company at a time, held for the longest a pass can run, so a pass that dies frees the company itself.
LEASE_MS = (MAX_DURATION_S + 15) * 1000

# Compare and delete: only this run's lease is freed.
RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"

IN_PROGRESS_MESSAGE = "Kvittojakten letar redan i det här företaget. Vänta tills den är klar."


@router.get("/receipt-hunt/agent-handoff", summary="Receipt hunt agent handoff", response_model=None)
@with_route_context("receipt_hunt.agent_handoff")
async def receipt_hunt_agent_handoff(request: Request, ctx: RouteContext) -> Response:
  """`clients` is which of Claude / ChatGPT / Grok this user has connected over MCP; `count` is the Att göra row's own
  number, so the button and the row never disagree. Read-only. The TS read api_keys with the service client (keys
  follow the person, not the company); here the request's session reads them by user, as tenancy scopes only
  company-scoped models."""
  clients = await onboarding_service.load_connected_ai_clients(ctx.session, ctx.user.id)
  count = await agent_service.count_verifikat_missing_document(ctx.session, ctx.company_id)
  return JSONResponse({"data": {"clients": clients, "count": count}})


def lease_key(company_id: str) -> str:
  return f"receipt-hunt:lease:{company_id}"


async def claim_pass_slot(company_id: str, run_id: str) -> bool:
  """Claim the company's single pass slot. Without Redis (local development, self-hosted) there is no shared store
  and the per-pass bounds remain the only limit; a Redis error does not refuse the press either (the lease guards
  cost, not access)."""
  redis = rate_limit_http.get_redis()
  if redis is None:
    return True
  try:
    return bool(await redis.set(lease_key(company_id), run_id, nx=True, px=LEASE_MS))
  except Exception:
    return True


async def release_pass_slot(company_id: str, run_id: str) -> None:
  """Free the slot, but only if this run still holds it."""
  redis = rate_limit_http.get_redis()
  if redis is None:
    return
  try:
    await redis.eval(RELEASE_SCRIPT, 1, lease_key(company_id), run_id)
  except Exception:
    # The lease expires on its own after LEASE_MS.
    pass


@router.post("/receipt-hunt/run", summary="Run one receipt hunt pass", response_model=None)
@with_route_context("receipt_hunt.run", require_write=True)
async def receipt_hunt_run(request: Request, ctx: RouteContext) -> Response:
  """A run of the hunt that a person asked for: a bounded pass that reports what it found and what is left, so the
  person decides whether to press again. Writes no journal entries: every pairing is an
  attach_document_to_transaction proposal that waits for approval. Reads nothing from the request: the per-press
  bounds are the server's. require_write: a press archives documents, files inbox items and stages proposals."""
  started_at = time.time() * 1000
  company_id = str(ctx.company_id)
  # Reading a PDF is what makes a fetched attachment matchable, and that is the paid AI tier.
  blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.ai)
  if blocked is not None:
    return blocked

  run_id = str(uuid.uuid4())
  # One pass at a time per company: a second in flight is a duplicate press, another tab or a script.
  if not await claim_pass_slot(company_id, run_id):
    return JSONResponse({"error": IN_PROGRESS_MESSAGE, "code": "RECEIPT_HUNT_IN_PROGRESS"}, status_code=409)

  result: dict[str, Any]
  try:
    budget = await rate_limit_http.check_rate_limit(
      prefix="receipt-hunt-day", identifier=company_id, max_requests=PASSES_PER_COMPANY_PER_DAY, window_ms=24 * 60 * 60 * 1000
    )
    if not budget.ok:
      return budget.response  # type: ignore[return-value]
    ctx.log.info("manual receipt hunt starting", companyId=company_id, runId=run_id, userId=str(ctx.user.id))
    result = dict(
      await with_ai_deadline(
        started_at + MODEL_STOP_MS,
        lambda: hunt.hunt_company(
          ctx.session,
          company_id,
          run_id,
          {"searchMail": True, "mailSearchLimit": PURCHASES_PER_RUN, "maxMails": MAILS_PER_RUN, "maxReceipts": RECEIPTS_PER_RUN},
        ),
      )
    )
  finally:
    await release_pass_slot(company_id, run_id)

  mail = result.get("mail") or {}
  searched = mail.get("searched") or 0
  # Only purchases the search can look for at all count as left: salary and tax runs are never searched.
  searchable = mail.get("searchable") or 0
  search_failures = mail.get("searchFailures") or 0
  fetched = mail.get("ingested") or 0
  if search_failures > 0:
    ctx.log.warning("manual receipt hunt: some mailboxes refused the search", companyId=company_id, runId=run_id, searchFailures=search_failures)
  ctx.log.info(
    "manual receipt hunt finished",
    companyId=company_id,
    runId=run_id,
    searched=searched,
    fetched=fetched,
    searchFailures=search_failures,
    proposed=result["proposed"],
  )
  return JSONResponse(
    {
      "data": {
        # What the person needs to decide whether to press again.
        "purchasesWithoutReceipt": result["candidates"],
        "searched": searched,
        "fetched": fetched,
        "proposed": result["proposed"],
        "remaining": max(0, searchable - searched),
        # Non-zero means a mailbox could not be read: zero fetched then means "we could not look".
        "searchFailures": search_failures,
      }
    }
  )
