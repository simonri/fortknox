"""The batched attest mail and the registrant notice; port of src/lib/email/send-attest-batch.ts."""

import asyncio
import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from api.logging import Logger
from api.mailer import brand_sender
from api.mailer.attest_batch_templates import (
  ATTEST_BATCH_TEMPLATE,
  AttestBatchEmailData,
  generate_attest_batch_email_html,
  generate_attest_batch_email_subject,
  generate_attest_batch_email_text,
)
from api.mailer.attest_notice_templates import (
  ATTEST_NOTICE_TEMPLATE,
  AttestNoticeEmailData,
  generate_attest_notice_email_html,
  generate_attest_notice_email_subject,
  generate_attest_notice_email_text,
)
from api.mailer.service import SendEmailOptions, SendEmailResult, get_email_service


@dataclass(frozen=True, slots=True)
class _Rendered:
  subject: str
  html: str
  text: str


# What came of a send:
# - sent: the provider took it.
# - unknown: it may have gone out (no answer in time, a server error, a lost reply; SendEmailResult.outcome_unknown
#   not False). Read it as sent: a mail is never sent twice, even if that means once is missed.
# - refused: the provider said no, or nothing was handed to it: nothing went out and a later try may go through.
# - unavailable: no mail service on this installation; no try ever will.
type AttestMailOutcome = Literal["sent", "unknown", "refused", "unavailable"]


@dataclass(frozen=True, slots=True)
class AttestMailSendResult:
  outcome: AttestMailOutcome


# How long a send may take before its outcome is read as unknown: well inside a cron run.
ATTEST_SEND_TIMEOUT_MS = 20_000

# Sends that outlived the timeout keep running, as the TS's Promise.race left them: held here so they finish.
_late_sends: set[asyncio.Task[SendEmailResult]] = set()


def _settle_late_send(task: asyncio.Task[SendEmailResult]) -> None:
  _late_sends.discard(task)
  if not task.cancelled():
    task.exception()


async def _send(company_id: UUID | str, email: str, log: Logger, template: str, render: Callable[[str | None], _Rendered]) -> AttestMailSendResult:
  """Brand mail (WL-13): the sender follows the brand of the company. Never raises."""
  try:
    # Reading the service can fail: then nothing reached the provider either.
    email_service = get_email_service()
    if not email_service.is_configured():
      log.warning("email service not configured: attest mail skipped", template=template)
      return AttestMailSendResult(outcome="unavailable")
    sender = await brand_sender.get_sender_for_company(company_id)
    mail = render(sender.brand.app_name if sender.brand is not None else None)
  except Exception as error:
    # Nothing reached the provider.
    log.exception("attest mail not prepared", error=str(error), template=template)
    return AttestMailSendResult(outcome="refused")
  try:
    task = asyncio.ensure_future(
      email_service.send_email(
        SendEmailOptions(
          to=email,
          subject=mail.subject,
          html=mail.html,
          text=mail.text,
          from_name=sender.from_name,
          from_address=sender.from_address,
          reply_to=sender.reply_to,
        )
      )
    )
    done, _ = await asyncio.wait({task}, timeout=ATTEST_SEND_TIMEOUT_MS / 1000)
    if not done:
      _late_sends.add(task)
      task.add_done_callback(_settle_late_send)
      log.warning("attest mail send timed out: it may have gone out", template=template)
      return AttestMailSendResult(outcome="unknown")
    result = task.result()
    if result.success:
      # The address is the recipient's and the URL carries the token: neither is logged.
      log.info("attest mail sent", template=template, messageId=result.message_id)
      return AttestMailSendResult(outcome="sent")
    refused = result.outcome_unknown is False
    log.error("attest mail send failed", error=result.error or "unknown", template=template, outcomeUnknown=not refused)
    return AttestMailSendResult(outcome="refused" if refused else "unknown")
  except Exception as error:
    # Raised while the request was out: the provider may have taken it.
    log.exception("attest mail send threw", error=str(error), template=template)
    return AttestMailSendResult(outcome="unknown")


async def send_attest_batch_mail(*, company_id: UUID | str, email: str, data: AttestBatchEmailData, log: Logger) -> AttestMailSendResult:
  """The batched attest mail to an attester: the invoices waiting on them and the link to answer them all
  (attest-mail-run.ts). `data.app_name` is replaced by the company's brand."""

  def render(app_name: str | None) -> _Rendered:
    branded = dataclasses.replace(data, app_name=app_name)
    return _Rendered(
      subject=generate_attest_batch_email_subject(branded), html=generate_attest_batch_email_html(branded), text=generate_attest_batch_email_text(branded)
    )

  return await _send(company_id, email, log, ATTEST_BATCH_TEMPLATE, render)


async def send_attest_notice_mail(*, company_id: UUID | str, email: str, data: AttestNoticeEmailData, log: Logger) -> AttestMailSendResult:
  """The registrant's notice: invoices past their due date without attest, or that nobody can attest
  (attest-mail-run.ts). `data.app_name` is replaced by the company's brand."""

  def render(app_name: str | None) -> _Rendered:
    branded = dataclasses.replace(data, app_name=app_name)
    return _Rendered(
      subject=generate_attest_notice_email_subject(branded), html=generate_attest_notice_email_html(branded), text=generate_attest_notice_email_text(branded)
    )

  return await _send(company_id, email, log, ATTEST_NOTICE_TEMPLATE, render)
