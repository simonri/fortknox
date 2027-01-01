"""The agents every company has (port of src/lib/agent-skills/agents.ts). Each curated skill is an agent of four parts:

- the workflow body (api.agent.skills.workflows), how to do the job;
- knowledge: the reviewed swedish-* rule packs of agent_atom_registry. `knowledge` is inlined when the agent starts,
  `references` are listed by id and loaded on demand;
- the company: `facts` names the company facts (api.arkiv.predicates) that change what the agent does, in its order,
  `agreements` adds the running agreements, and `areas` routes the company's industry and company-form sections;
- connections: `bank`, `skatteverket` and `peppol` can be checked here; `mail` and `browser` live in the customer's own AI
  client and are only named.
"""

from dataclasses import dataclass
from typing import Final, Literal, TypeGuard, get_args

from api.agent.skills.areas import Area
from api.agent.skills.registry import RegistrySkillId

type CheckableConnection = Literal["bank", "skatteverket", "peppol"]
type AgentConnection = CheckableConnection | Literal["mail", "browser"]


@dataclass(frozen=True, slots=True)
class AgentDefinition:
  knowledge: tuple[str, ...]
  references: tuple[str, ...]
  connections: tuple[AgentConnection, ...]
  facts: tuple[str, ...]
  agreements: bool
  # Areas of work this flow does: the company's pack sections tagged with any of them are inlined.
  areas: tuple[Area, ...]


_COMPLIANCE: Final = "horizontal/swedish-accounting-compliance"
_VAT: Final = "horizontal/swedish-vat"
_INVOICE: Final = "horizontal/swedish-invoice-compliance"
_YEAR_END: Final = "horizontal/swedish-year-end-closing"
_PAYROLL: Final = "horizontal/swedish-payroll"
_ASSETS: Final = "horizontal/swedish-asset-accounting"
_REPORTING: Final = "horizontal/swedish-financial-reporting"
_TAX: Final = "horizontal/swedish-tax-planning"

# Community sharing (share, upvote, community items and authors): the page, the knowledge picker and the share route all read
# this one switch. Shared items are reviewed and published through the public MIT repo erp-mafia/accounted-skills. Withdrawing
# returns an item to private and hides a published text from every AI at once.
COMMUNITY_OPEN = True

# What a company's own agent carries until the company changes it: the accounting law every flow stands on.
OWN_AGENT_KNOWLEDGE: Final[tuple[str, ...]] = (_COMPLIANCE,)

AGENTS: Final[dict[RegistrySkillId, AgentDefinition]] = {
  "bookkeep": AgentDefinition(
    knowledge=(_COMPLIANCE, _VAT),
    references=(f"{_COMPLIANCE}/bas-kontoplan", f"{_VAT}/vat-compliance-reference", f"{_ASSETS}/accounts-and-registry"),
    connections=("bank", "mail"),
    facts=("accounting_method", "vat_registered", "vat_method", "business_description", "sni_codes", "top_counterparty", "monthly_cost_baseline"),
    agreements=True,
    areas=("lopande",),
  ),
  "kvittojakten": AgentDefinition(
    knowledge=(_COMPLIANCE, _INVOICE),
    references=(f"{_COMPLIANCE}/bfl-bfnar", f"{_INVOICE}/invoice-rules"),
    connections=("mail", "browser"),
    facts=("business_description", "top_counterparty"),
    agreements=False,
    areas=("lopande",),
  ),
  "reconcile-month": AgentDefinition(
    knowledge=(_COMPLIANCE,),
    references=(f"{_COMPLIANCE}/bas-kontoplan", f"{_COMPLIANCE}/skatteverket"),
    connections=("bank", "skatteverket"),
    facts=("bank_connection", "loan_balance", "monthly_cost_baseline"),
    agreements=True,
    areas=("lopande",),
  ),
  "month-end-close": AgentDefinition(
    knowledge=(_COMPLIANCE, _VAT),
    references=(f"{_COMPLIANCE}/bfl-bfnar", f"{_VAT}/vat-compliance-reference"),
    connections=("bank", "skatteverket"),
    facts=("accounting_method", "vat_period", "vat_method", "fiscal_year", "bank_connection", "monthly_cost_baseline"),
    agreements=True,
    areas=("lopande", "moms"),
  ),
  "quarterly-vat-review": AgentDefinition(
    knowledge=(_VAT, _COMPLIANCE),
    references=(f"{_VAT}/vat-compliance-reference", f"{_COMPLIANCE}/skatteverket"),
    connections=("skatteverket",),
    facts=("vat_registered", "vat_period", "vat_method", "accounting_method", "f_skatt", "sni_codes"),
    agreements=False,
    areas=("moms",),
  ),
  "payroll-monthly": AgentDefinition(
    knowledge=(_PAYROLL,),
    references=tuple(f"{_PAYROLL}/{r}" for r in ("agi-filing", "tax-tables", "social-charges", "vacation-pay", "sick-pay", "benefits", "bas-7xxx")),
    connections=("skatteverket", "bank"),
    facts=("employer_registered", "employee_count", "employee_range_registry", "monthly_salary_cost", "beneficial_owners"),
    agreements=False,
    areas=("lon",),
  ),
  "invoicing-rules": AgentDefinition(
    knowledge=(_INVOICE, _VAT),
    references=(
      f"{_INVOICE}/invoice-rules",
      "horizontal/swedish-e-invoicing/swedish-cius-and-specifics",
      "horizontal/swedish-e-invoicing/consumer-and-b2c",
    ),
    # Invoices go out by e-mail; Peppol is optional, so the agent does not wait on it.
    connections=(),
    facts=("legal_name", "org_number", "registered_office", "f_skatt", "vat_registered", "sni_codes"),
    agreements=False,
    areas=("fakturering",),
  ),
  "kreditfaktura-process": AgentDefinition(
    knowledge=(_INVOICE, _VAT),
    references=(f"{_INVOICE}/invoice-rules",),
    connections=(),
    facts=("vat_registered", "accounting_method"),
    agreements=False,
    areas=("fakturering",),
  ),
  "year-end-close": AgentDefinition(
    knowledge=(_YEAR_END, _ASSETS, _REPORTING),
    references=(
      *(f"{_YEAR_END}/{r}" for r in ("closing-process", "journal-entries", "k2-vs-k3", "tax-calculations")),
      f"{_ASSETS}/depreciation",
      f"{_REPORTING}/ink2-form-logic",
      "horizontal/swedish-sru-filing/sru-codes",
    ),
    connections=("skatteverket",),
    facts=(
      "fiscal_year",
      "accounting_method",
      "share_capital",
      "share_count",
      "board",
      "signatories_rule",
      "auditor",
      "loan_balance",
      "revenue_12m",
      "employee_range_registry",
    ),
    agreements=True,
    areas=("bokslut",),
  ),
  "tax-planning": AgentDefinition(
    knowledge=(_TAX, _YEAR_END),
    references=(
      *(f"{_TAX}/{r}" for r in ("312-regler", "periodiseringsfond", "overavskrivningar", "strategy-and-interactions")),
      f"{_PAYROLL}/social-charges",
    ),
    connections=(),
    facts=("fiscal_year", "share_capital", "share_count", "beneficial_owners", "board", "revenue_12m", "monthly_salary_cost", "loan_balance"),
    agreements=True,
    areas=("bokslut",),
  ),
}

CHECKABLE_CONNECTIONS: Final[tuple[CheckableConnection, ...]] = get_args(CheckableConnection.__value__)

# Where the user fixes a missing connection.
CONNECTION_SETTINGS: Final[dict[CheckableConnection, str]] = {
  "bank": "/settings/banking",
  "skatteverket": "/settings/tax",
  "peppol": "/settings/peppol",
}


def is_checkable(connection: AgentConnection) -> TypeGuard[CheckableConnection]:
  return connection in CHECKABLE_CONNECTIONS


def is_agent_id(value: str) -> TypeGuard[RegistrySkillId]:
  """Whether a string names a curated agent."""
  return value in AGENTS
