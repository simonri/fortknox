"""platform.api.09's mail templates against Accounted, byte for byte: subject, html and text of every template over
the fixture docs/port/tools/parity/record_platform_mail_templates.py records (2076 cases), with
platform.api.10's signing request and signed copy mails ported early."""

import re
from collections.abc import Callable
from typing import Any

import pytest
from api.companies import service as companies
from api.mailer import (
  attest_batch_templates,
  attest_decision_templates,
  attest_notice_templates,
  attest_request_templates,
  bank_connect_invite_templates,
  bank_switch_templates,
  payment_failed_templates,
  payment_signing_request_templates,
  peppol_plan_required_templates,
  signing_completed_templates,
  signing_request_templates,
)
from api.signing import format as signing_format
from api.signing import logo as signing_logo
from api.signing.logo import MailLogo
from api.tests.parity.conftest import ParityFixture, parity_diff
from api.tests.platform.mail_fakes import ACCOUNTED_BRANDING
from api.transactions.payments import signing_link_expiry

_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")


def _snake(data: dict[str, Any]) -> dict[str, Any]:
  return {_CAMEL.sub("_", k).lower(): v for k, v in data.items()}


def _batch(d: dict[str, Any]) -> attest_batch_templates.AttestBatchEmailData:
  s = _snake(d)
  s["invoices"] = [attest_batch_templates.AttestBatchEmailInvoice(**_snake(i)) for i in s["invoices"]]
  return attest_batch_templates.AttestBatchEmailData(**s)


def _notice(d: dict[str, Any]) -> attest_notice_templates.AttestNoticeEmailData:
  s = _snake(d)
  s["invoices"] = [attest_notice_templates.AttestNoticeEmailInvoice(**_snake(i)) for i in s["invoices"]]
  return attest_notice_templates.AttestNoticeEmailData(**s)


def _decision(d: dict[str, Any]) -> attest_decision_templates.AttestDecisionEmailData:
  s = _snake(d)
  s["invoices"] = [attest_decision_templates.AttestDecisionEmailInvoice(**_snake(i)) for i in s["invoices"]]
  return attest_decision_templates.AttestDecisionEmailData(**s)


def _failed(d: dict[str, Any]) -> payment_failed_templates.PaymentFailedEmailData:
  s = _snake(d)
  s["payments"] = [payment_failed_templates.PaymentFailedEmailLine(**_snake(p)) for p in s["payments"]]
  return payment_failed_templates.PaymentFailedEmailData(**s)


def _logo(value: dict[str, Any] | None) -> MailLogo | None:
  return MailLogo(**value) if value is not None else None


def _signing_request(d: dict[str, Any]) -> signing_request_templates.SigningRequestEmailData:
  s = _snake(d)
  s["logo"] = _logo(s.get("logo"))
  return signing_request_templates.SigningRequestEmailData(**s)


def _signing_completed(d: dict[str, Any]) -> signing_completed_templates.SigningCompletedEmailData:
  s = _snake(d)
  s["logo"] = _logo(s.get("logo"))
  s["signers"] = [signing_completed_templates.SigningCompletedSigner(**_snake(x)) for x in s["signers"]]
  return signing_completed_templates.SigningCompletedEmailData(**s)


def _render(m: Any, prefix: str, data: Any, *, subject_takes_data: bool = True) -> dict[str, str]:
  subject = getattr(m, f"generate_{prefix}_email_subject")
  return {
    "subject": subject(data) if subject_takes_data else subject(),
    "html": getattr(m, f"generate_{prefix}_email_html")(data),
    "text": getattr(m, f"generate_{prefix}_email_text")(data),
  }


RENDER: dict[str, Callable[[dict[str, Any]], dict[str, str]]] = {
  "attest_batch": lambda d: _render(attest_batch_templates, "attest_batch", _batch(d)),
  "attest_notice": lambda d: _render(attest_notice_templates, "attest_notice", _notice(d)),
  "attest_decision": lambda d: _render(attest_decision_templates, "attest_decision", _decision(d)),
  "attest_request": lambda d: _render(attest_request_templates, "attest_request", attest_request_templates.AttestRequestEmailData(**_snake(d))),
  "bank_connect_invite": lambda d: _render(
    bank_connect_invite_templates, "bank_connect_invite", bank_connect_invite_templates.BankConnectInviteEmailData(**_snake(d))
  ),
  "bank_switch": lambda d: _render(bank_switch_templates, "bank_switch", bank_switch_templates.BankSwitchEmailData(**_snake(d))),
  "payment_failed": lambda d: _render(payment_failed_templates, "payment_failed", _failed(d)),
  "payment_signing_request": lambda d: _render(
    payment_signing_request_templates, "payment_signing_request", payment_signing_request_templates.PaymentSigningRequestEmailData(**_snake(d))
  ),
  "peppol_plan_required": lambda d: _render(
    peppol_plan_required_templates, "peppol_plan_required", peppol_plan_required_templates.PeppolPlanRequiredEmailData(**_snake(d)), subject_takes_data=False
  ),
  "signing_request": lambda d: _render(signing_request_templates, "signing_request", _signing_request(d)),
  "signing_completed": lambda d: _render(signing_completed_templates, "signing_completed", _signing_completed(d)),
}


class TestMailTemplatesApi09Parity:
  def test_every_template_renders_what_accounted_renders(self, parity_fixture: Callable[[str], ParityFixture], monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = parity_fixture("platform/mail_templates_api09.expected.json.gz")
    monkeypatch.setattr(companies, "get_branding", lambda: ACCOUNTED_BRANDING)
    failures: list[str] = []
    seen: set[str] = set()
    for i, case in enumerate(fixture.cases):
      template, data = case.args
      seen.add(template)
      expected = dict(case.result)
      # banking's formatSigningLinkExpiry is a stub until banking.api.15: it answers what the TS printed.
      expiry = expected.pop("expiry", None)
      monkeypatch.setattr(signing_link_expiry, "format_signing_link_expiry", lambda _iso, expiry=expiry: expiry)
      # corporate's signing leaves likewise, until corporate.api.07.
      initials, moment, short = expected.pop("initials", None), expected.pop("moment", None), expected.pop("short", None)
      monkeypatch.setattr(signing_logo, "company_initials", lambda _name, initials=initials: initials)
      monkeypatch.setattr(signing_format, "format_signing_moment", lambda _iso, moment=moment: moment)
      monkeypatch.setattr(signing_format, "format_signing_short_moment", lambda iso, short=short: short[iso])
      diffs = parity_diff(RENDER[template](data), expected)
      if diffs and len(failures) < 10:
        failures.append(f"case {i} ({template}): " + "; ".join(diffs)[:2000])
    assert seen == set(RENDER)
    assert not failures, "\n".join(failures)
