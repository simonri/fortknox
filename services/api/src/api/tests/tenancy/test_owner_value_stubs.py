"""Pins the owner-module values tenancy.api.01 copied before their owners land (RULINGS 1): each must stay equal to
Accounted's TS source until the owner replaces it with its port.

- lib/invoices/branding-constants.ts: LOGO_UPLOAD_MAX_MB = 10, INVOICE_FONT_UPLOAD_MAX_MB = 5 (bytes = MB * 1024 * 1024)
- lib/company-lookup/types.ts: COMPANY_SUGGEST_MAX = 6
- lib/deadlines/status-engine.ts: ACTION_NEEDED_THRESHOLD_DAYS = 14
- lib/packs/schema.ts: PACK_CATEGORIES, PACK_ENTITY_TYPES, PACK_LINE_TYPES
- lib/bookkeeping/booking-template-schemas.ts: BookingTemplateLineSchema
- lib/operations/access.ts: COMPANY_ADMIN_ROLES = ['owner', 'admin'] (agent's; tenancy.delta.01)
- lib/api/schemas.ts: CheckOrgNumberBodySchema = { org_number: z.string().trim().min(1).max(20) } (platform's; tenancy.delta.01)
- lib/tax/ku-signal.ts: OWNER_LOAN_ACCOUNTS = ['2393', '2893'], DIVIDEND_ACCOUNT = '2898' (tax's; tenancy.delta.02)
- lib/auth/invite-token-header.ts: INVITE_TOKEN_HEADER = 'X-Invite-Token'; lib/auth/invite-gone.ts: INVITE_GONE_REASONS (auth's; tenancy.delta.02)
- lib/skatteverket/skattekonto-account.ts: SKATTEKONTO_ACCOUNT_DEFAULT = '1630' (skatteverket's; tenancy.delta.02)
"""

from typing import get_args

import pytest
from api.bookkeeping.service import BookingTemplateCategory, BookingTemplateEntityType, BookingTemplateLineSchema, BookingTemplateLineType
from api.common.zod import ZodValidationError, parse
from api.company_lookup.service import COMPANY_SUGGEST_MAX
from api.deadlines.service import ACTION_NEEDED_THRESHOLD_DAYS
from api.invoices import service as invoices


def test_branding_constants() -> None:
  assert (invoices.LOGO_UPLOAD_MAX_MB, invoices.LOGO_UPLOAD_MAX_BYTES) == (10, 10 * 1024 * 1024)
  assert (invoices.INVOICE_FONT_UPLOAD_MAX_MB, invoices.INVOICE_FONT_UPLOAD_MAX_BYTES) == (5, 5 * 1024 * 1024)


def test_company_suggest_max() -> None:
  assert COMPANY_SUGGEST_MAX == 6


def test_action_needed_threshold_days() -> None:
  assert ACTION_NEEDED_THRESHOLD_DAYS == 14


def test_pack_enums() -> None:
  assert get_args(BookingTemplateCategory.__value__) == (
    "eu_trade",
    "tax_account",
    "private_transfer",
    "salary",
    "representation",
    "year_end",
    "vat",
    "financial",
    "other",
  )
  assert get_args(BookingTemplateEntityType.__value__) == ("all", "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening")
  assert get_args(BookingTemplateLineType.__value__) == ("business", "vat", "settlement")


@pytest.mark.parametrize(
  ("line", "ok"),
  [
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business"}, True),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "ratio": 10, "vat_rate": 1}, True),
    ({"account": "501", "label": "Hyra", "side": "debit", "type": "business"}, False),
    ({"account": "5010", "label": "", "side": "debit", "type": "business"}, False),
    ({"account": "5010", "label": "Hyra", "side": "both", "type": "business"}, False),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "ratio": 10.5}, False),
    ({"account": "5010", "label": "Hyra", "side": "debit", "type": "business", "vat_rate": -0.1}, False),
  ],
)
def test_booking_template_line_schema(line: dict[str, object], ok: bool) -> None:
  if ok:
    parse(BookingTemplateLineSchema, line)
  else:
    with pytest.raises(ZodValidationError):
      parse(BookingTemplateLineSchema, line)


def test_company_admin_roles() -> None:
  from api.agent.service import COMPANY_ADMIN_ROLES

  assert COMPANY_ADMIN_ROLES == ("owner", "admin")


@pytest.mark.parametrize(
  ("body", "ok", "parsed"),
  [
    ({"org_number": " 556012-5790 "}, True, "556012-5790"),
    ({"org_number": "1" * 20}, True, "1" * 20),
    ({"org_number": "1" * 21}, False, None),
    ({"org_number": "   "}, False, None),
    ({}, False, None),
    ({"org_number": 5560125790}, False, None),
  ],
)
def test_check_org_number_body_schema(body: dict[str, object], ok: bool, parsed: str | None) -> None:
  from api.common.api_schemas.tail import CheckOrgNumberBodySchema

  if ok:
    assert parse(CheckOrgNumberBodySchema, body).org_number == parsed
  else:
    with pytest.raises(ZodValidationError):
      parse(CheckOrgNumberBodySchema, body)


def test_ku_signal_accounts() -> None:
  from api.tax import service as tax

  assert (tax.OWNER_LOAN_ACCOUNTS, tax.DIVIDEND_ACCOUNT) == (("2393", "2893"), "2898")


def test_invite_token_header_and_gone_reasons() -> None:
  from api.auth import service as auth

  assert auth.INVITE_TOKEN_HEADER == "X-Invite-Token"
  assert auth.INVITE_GONE_REASONS == ("used", "used_other_account", "revoked", "expired")


def test_skattekonto_account_default() -> None:
  from api.skatteverket import service as skatteverket

  assert skatteverket.SKATTEKONTO_ACCOUNT_DEFAULT == "1630"


# tenancy.api.05's owner values.


def test_development_model_values() -> None:
  # lib/bokslut/assets/development-model.ts: DEVELOPMENT_MODELS, DevelopmentModelSchema, DevelopmentModelRefusedError.
  from api.closing import service as closing

  assert closing.DEVELOPMENT_MODELS == ("expense", "capitalise")
  assert parse(closing.DevelopmentModelSchema, {"development_expenditure_model": "capitalise"}).development_expenditure_model == "capitalise"
  with pytest.raises(ZodValidationError):
    parse(closing.DevelopmentModelSchema, {"development_expenditure_model": "both"})
  not_k3, capitalised = closing.DevelopmentModelRefusedError("not_k3"), closing.DevelopmentModelRefusedError("capitalised_assets")
  assert (not_k3.code, not_k3.reason) == ("DEVELOPMENT_MODEL_REFUSED", "not_k3")
  assert str(not_k3) == (
    "Modellen för internt upparbetade immateriella tillgångar väljs bara enligt K3 (punkt 18.7); enligt K2 kostnadsförs eget utvecklingsarbete alltid."
  )
  assert str(capitalised) == " ".join(
    (
      "Aktiverat eget utvecklingsarbete finns i anläggningsregistret.",
      "Ett byte till kostnadsföringsmodellen är ett byte av redovisningsprincip (K3 kap. 10) och görs inte här.",
    )
  )


def test_data_choices() -> None:
  # lib/legal/data-choices.ts: DATA_CHOICES, DATA_CHOICE_CONFIG_KEYS (workspace's).
  from api.workspace import service as workspace

  assert workspace.DATA_CHOICES == ("ai", "pooling", "contribution")
  assert workspace.DATA_CHOICE_CONFIG_KEYS == {"ai": "ai", "pooling": "data:pooling", "contribution": "data:contribution"}


def test_switchable_package_ids() -> None:
  # lib/suggestions/package-switch.ts: every package of lib/modules/packages.ts with switchable: true (agent's).
  from api.agent import service as agent

  assert agent.SWITCHABLE_PACKAGE_IDS == (
    "bank",
    "customer-invoices",
    "supplier-invoices-and-payments",
    "receipts-and-documents",
    "expenses",
    "payroll",
    "assets",
    "pos-and-webshop",
  )
  assert (agent.PACKAGES_ENABLE.id, agent.PACKAGES_DISABLE.id) == ("packages.enable", "packages.disable")


@pytest.mark.parametrize(
  ("schema", "body", "ok"),
  [
    ("SetSkattekontoAccountSchema", {"account": "1630"}, True),
    ("SetSkattekontoAccountSchema", {"account": "2012"}, True),
    ("SetSkattekontoAccountSchema", {"account": "1930"}, False),
    ("SetSkattekontoAccountSchema", {"account": 1630}, False),
    ("SetSkattekontoAccountSchema", {}, False),
    ("SkattekontoTransferDraftSchema", {}, True),
    ("SkattekontoTransferDraftSchema", {"entry_date": "2026-10-14"}, True),
    ("SkattekontoTransferDraftSchema", {"entry_date": "2026-13-45"}, False),
    ("SkattekontoTransferDraftSchema", {"entry_date": "2026-02-30"}, False),
    ("PackageSwitchBodySchema", {"enabled": True}, True),
    ("PackageSwitchBodySchema", {"enabled": False, "dry_run": True}, True),
    ("PackageSwitchBodySchema", {}, False),
    ("PackageSwitchBodySchema", {"enabled": "true"}, False),
    ("PackageSwitchBodySchema", {"enabled": True, "dry_run": 1}, False),
  ],
)
def test_tenancy_api_05_body_schemas(schema: str, body: dict[str, object], ok: bool) -> None:
  # lib/api/schemas.ts (platform's): SetSkattekontoAccountSchema, SkattekontoTransferDraftSchema, PackageSwitchBodySchema.
  from api.common.api_schemas import settings, tail

  model = getattr(settings, schema, None) or getattr(tail, schema)
  if ok:
    parse(model, body)
  else:
    with pytest.raises(ZodValidationError):
      parse(model, body)
