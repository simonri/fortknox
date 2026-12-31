"""Digital mailboxes (Kivra, Billo): the one shape both providers are read and written through, so the Inkorg sync, the invoice send and
the payslip send never branch on the provider (port of src/lib/digital-mailboxes/types.ts). Provider specifics live in kivra.py and
billo.py.

A configured provider is `{id, config, receiver, sender}`: a receiver or sender is None when this deployment holds no credentials for
that direction. What passes through them are dicts with the TS's field names:

- account, where the company's mailbox is at the provider: `{accountRef, mailboxRef}` (Kivra: company_key and None; Billo:
  partnerCustomerId and enrollmentId).
- recipient: `{kind: 'company', orgNumber}` or `{kind: 'person', personnummer}`.
- payment, how the recipient pays, shown in the mailbox so nobody re-types the OCR: `{amount (SEK), dueDate, method, account, reference,
  referenceType}`, method 'bankgiro' or 'plusgiro', referenceType 'ocr' or, when the invoice prints none, 'invoice_number'.
- statement, a payslip's figures for a provider that shows them next to its PDF (Kivra's salaryslip): `{employer: {name, orgNumber,
  streetAddress, postalCode, city, country, email, phone}, periodStart, periodEnd, payoutDate, grossPay, taxDeducted, netPay,
  yearToDateGrossPay, yearToDateTax}`."""

from datetime import datetime
from typing import Any, Literal, Protocol, TypeGuard

type DigitalMailboxProviderId = Literal["kivra", "billo"]

DIGITAL_MAILBOX_PROVIDERS: tuple[DigitalMailboxProviderId, ...] = ("kivra", "billo")


def is_digital_mailbox_provider(value: Any) -> TypeGuard[DigitalMailboxProviderId]:
  return isinstance(value, str) and value in DIGITAL_MAILBOX_PROVIDERS


class MailboxReceiver(Protocol):
  """Receiving: the company's own mailbox."""

  async def list_documents(self, account: dict[str, str | None], since: datetime | None) -> list[dict[str, str | None]]:
    """Documents received at or after `since` (all of them when None), in any order: `{ref, receivedAt}`, receivedAt None when the
    provider does not say."""
    ...

  async def get_document(self, account: dict[str, str | None], ref: str) -> dict[str, Any]:
    """`{document, files}`. The document is `{ref, receivedAt, subject, senderName, senderOrgNumber (ten digits), kind ('invoice',
    'receipt', 'letter', 'other'), meta}`, meta the provider's own metadata, kept with the arrival as hints and never file bodies. The
    files are its PDF and image parts only, in the provider's order: `{name, contentType, bytes}`."""
    ...


class MailboxSender(Protocol):
  """Sending: the company as a sender to recipients' mailboxes. A provider that answers a pending registration also has
  `check_sender_request(request_ref)`: where that request stands now, as a registration."""

  @property
  def payslip_reaches_non_users(self) -> bool:
    """Whether a payslip reaches a person without a mailbox at this provider (Billo SendEasy sends a BankID-protected link by email or
    SMS)."""
    ...

  @property
  def payslip_needs_employer_contact(self) -> bool:
    """Whether a payslip carries the employer's address, email and phone (Kivra's salaryslip requires them), so the send refuses up
    front while the company settings lack one."""
    ...

  async def register_sender(self, company: dict[str, str]) -> dict[str, str]:
    """The company's (`{orgNumber, name}`) sender identity (tenant), created or found by its organisationsnummer. Idempotent: the same
    company answers the same key. `{status: 'active', tenantRef}`, or `{status: 'pending' | 'rejected', requestRef}` when the company is
    already a sender at the provider through another service, so Fortknox has asked for access to that sender and the provider decides
    (Kivra's request_access)."""
    ...

  async def is_reachable(self, tenant_ref: str, recipient: dict[str, str]) -> bool:
    """Whether the recipient has a mailbox this sender may deliver to."""
    ...

  async def send_invoice(self, tenant_ref: str, recipient: dict[str, str], invoice: dict[str, Any]) -> dict[str, str | None]:
    """`{subject, generatedAt, invoiceNumber, pdf: {name, bytes}, payment}`, payment None when the invoice carries no Swedish giro to
    pay to: sent as a document. Answers `{providerRef}`, the provider's id for what it received, when it answered one."""
    ...

  async def send_payslip(self, tenant_ref: str, personnummer: str, payslip: dict[str, Any]) -> dict[str, str | None]:
    """`{subject, generatedAt, pdf, statement, firstName, lastName, email, phone}`, the last four for a provider that reaches non-users
    by a link (Billo SendEasy). Answers `{providerRef}`."""
    ...
