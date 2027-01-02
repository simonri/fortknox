import type { RegistrySkillId } from "./registry";

/**
 * Each curated skill is an agent: the browser's copy of what the Skills pages read of AGENTS in Accounted's
 * src/lib/agent-skills/agents.ts (the knowledge it ships with, the connections it works with, the company facts it
 * reads). The API's table is api.agent.skills.agents, which agents.test.ts pins this to; the references, agreements and
 * areas are read there only.
 */
export type AgentConnection =
  | "bank"
  | "skatteverket"
  | "peppol"
  | "mail"
  | "browser";

export interface AgentDefinition {
  knowledge: readonly string[];
  connections: readonly AgentConnection[];
  facts: readonly string[];
}

const COMPLIANCE = "horizontal/swedish-accounting-compliance";
const VAT = "horizontal/swedish-vat";
const INVOICE = "horizontal/swedish-invoice-compliance";
const YEAR_END = "horizontal/swedish-year-end-closing";

/** Whether community items and author pages are open to everyone. */
export const COMMUNITY_OPEN = true;

/** What a company's own agent carries until the company changes it: the accounting law every flow stands on. */
export const OWN_AGENT_KNOWLEDGE: readonly string[] = [COMPLIANCE];

export const AGENTS: Record<RegistrySkillId, AgentDefinition> = {
  bookkeep: {
    knowledge: [COMPLIANCE, VAT],
    connections: ["bank", "mail"],
    facts: [
      "accounting_method",
      "vat_registered",
      "vat_method",
      "business_description",
      "sni_codes",
      "top_counterparty",
      "monthly_cost_baseline",
    ],
  },
  kvittojakten: {
    knowledge: [COMPLIANCE, INVOICE],
    connections: ["mail", "browser"],
    facts: ["business_description", "top_counterparty"],
  },
  "reconcile-month": {
    knowledge: [COMPLIANCE],
    connections: ["bank", "skatteverket"],
    facts: ["bank_connection", "loan_balance", "monthly_cost_baseline"],
  },
  "month-end-close": {
    knowledge: [COMPLIANCE, VAT],
    connections: ["bank", "skatteverket"],
    facts: [
      "accounting_method",
      "vat_period",
      "vat_method",
      "fiscal_year",
      "bank_connection",
      "monthly_cost_baseline",
    ],
  },
  "quarterly-vat-review": {
    knowledge: [VAT, COMPLIANCE],
    connections: ["skatteverket"],
    facts: [
      "vat_registered",
      "vat_period",
      "vat_method",
      "accounting_method",
      "f_skatt",
      "sni_codes",
    ],
  },
  "payroll-monthly": {
    knowledge: ["horizontal/swedish-payroll"],
    connections: ["skatteverket", "bank"],
    facts: [
      "employer_registered",
      "employee_count",
      "employee_range_registry",
      "monthly_salary_cost",
      "beneficial_owners",
    ],
  },
  "invoicing-rules": {
    knowledge: [INVOICE, VAT],
    // Invoices go out by e-mail from the product; Peppol is optional, so the agent does not wait on it.
    connections: [],
    facts: [
      "legal_name",
      "org_number",
      "registered_office",
      "f_skatt",
      "vat_registered",
      "sni_codes",
    ],
  },
  "kreditfaktura-process": {
    knowledge: [INVOICE, VAT],
    connections: [],
    facts: ["vat_registered", "accounting_method"],
  },
  "year-end-close": {
    knowledge: [
      YEAR_END,
      "horizontal/swedish-asset-accounting",
      "horizontal/swedish-financial-reporting",
    ],
    connections: ["skatteverket"],
    facts: [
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
    ],
  },
  "tax-planning": {
    knowledge: ["horizontal/swedish-tax-planning", YEAR_END],
    connections: [],
    facts: [
      "fiscal_year",
      "share_capital",
      "share_count",
      "beneficial_owners",
      "board",
      "revenue_12m",
      "monthly_salary_cost",
      "loan_balance",
    ],
  },
};

/** Connections the product can check; `mail` and `browser` sit in the AI client. */
export const CHECKABLE_CONNECTIONS = [
  "bank",
  "skatteverket",
  "peppol",
] as const;
export type CheckableConnection = (typeof CHECKABLE_CONNECTIONS)[number];

export function isCheckable(
  connection: AgentConnection,
): connection is CheckableConnection {
  return (CHECKABLE_CONNECTIONS as readonly string[]).includes(connection);
}

/** Whether a string names a curated agent. */
export function isAgentId(value: string): value is RegistrySkillId {
  return value in AGENTS;
}
