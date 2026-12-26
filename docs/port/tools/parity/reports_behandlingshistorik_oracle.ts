/**
 * Oracle for the behandlingshistorik (reports.api.03), its categories and PDF: BehandlingshistorikPDF rendered by react-pdf as
 * base64, whose text record_reports_behandlingshistorik.py extracts with pypdfium2, and the category labels in order; and its
 * events: auditRowToEvent, and generateBehandlingshistorik over a client that answers canned rows. Nothing here is Accounted
 * code beyond what it imports.
 */

import { createRequire } from "node:module";
import type * as ReactPdf from "@react-pdf/renderer";
import { PREDICATES } from "@/lib/arkiv/facts/predicates";
import { parseGrantPolicyVersion } from "@/lib/grants/types";
import {
  AUDITED_TABLES,
  auditRowToEvent,
  behandlingshistorikSheetSpecs,
  formatActorLabel,
  GLOBAL_ACTIONS,
  GLOBAL_AUDITED_TABLES,
  generateBehandlingshistorik,
} from "@/lib/reports/behandlingshistorik";
import {
  BehandlingshistorikPDF,
  pdfText,
} from "@/lib/reports/behandlingshistorik-pdf-template";
import {
  BEHANDLINGSHISTORIK_CATEGORIES,
  BEHANDLINGSHISTORIK_CATEGORY_LABELS,
  type BehandlingshistorikReport,
} from "@/lib/reports/behandlingshistorik-types";
import { approvalDoorOf } from "@/lib/suggestion-log/approval-door";

const { renderToBuffer }: typeof ReactPdf = createRequire(
  `${process.cwd()}/package.json`,
)("@react-pdf/renderer");

export const printed = (value: string) => pdfText(value);

export const categoryLabels = () =>
  BEHANDLINGSHISTORIK_CATEGORIES.map((c) => [
    c,
    BEHANDLINGSHISTORIK_CATEGORY_LABELS[c],
  ]);

export const renderPdf = async (report: BehandlingshistorikReport) =>
  (await renderToBuffer(BehandlingshistorikPDF({ report }))).toString("base64");

// ── the events and the report ──────────────────────────────────────────

type Row = Record<string, any>;

const byId = (rows: Row[]) => new Map(rows.map((r) => [r.id, r] as const));

export const constants = () => ({
  tables: AUDITED_TABLES,
  globalTables: GLOBAL_AUDITED_TABLES,
  globalActions: GLOBAL_ACTIONS,
  predicates: Object.fromEntries(
    Object.entries(PREDICATES).map(([k, d]) => [k, d.label]),
  ),
});

/** auditRowToEvent with verifikat to look up, and the event's actor as the report labels it. */
export const auditEvent = (row: Row, linked: Row[], entries: Row[]) => {
  const event = auditRowToEvent(row as any, {
    rattelseMetadataAt: new Map([
      ["entry-1", [Date.parse("2026-03-10T10:00:00Z")]],
    ]),
    entryById: byId(entries) as any,
    linkedEntryById: byId(linked) as any,
  });
  return (
    event && {
      ...event,
      label: formatActorLabel(event.actor, new Map([["user-1", "anna"]])),
    }
  );
};

/** A client that answers each table's rows whatever the filters, one page of them. */
const client = (tables: Record<string, Row[]>, rpcs: Record<string, Row>) => ({
  from: (table: string) => {
    const rows = tables[table] ?? [];
    const builder: any = new Proxy(
      {},
      {
        get: (_, name) => {
          if (name === "then")
            return (resolve: (v: unknown) => void) =>
              resolve({ data: rows, error: null });
          if (name === "maybeSingle" || name === "single")
            return async () => ({ data: rows[0] ?? null, error: null });
          return () => builder;
        },
      },
    );
    return builder;
  },
  rpc: async (fn: string) => ({ data: [rpcs[fn]], error: null }),
});

export const report = async (year: Row) => {
  const flat = (rows: Row[], name: string, keys: Record<string, string>) =>
    rows.map((row) => ({
      ...row,
      [name]: Object.fromEntries(
        Object.entries(keys).map(([k, from]) => [k, row[from]]),
      ),
    }));
  const tables = {
    fiscal_periods: [
      {
        id: "period-1",
        name: "RÅ 2026",
        period_start: "2026-01-01",
        period_end: "2026-12-31",
      },
    ],
    company_settings: [
      { company_name: "Å & Ö AB", org_number: "556677-8899" },
    ],
    journal_entries: year.linked,
    company_migration_resets: year.resets,
    sie_imports: year.sie_imports,
    bank_file_imports: year.bank_file_imports,
    app_releases: year.releases,
    company_facts: year.facts,
    activities: flat(year.activities, "agents", {
      name: "agent_name",
      version: "agent_version",
    }),
    collection_cases: flat(year.collection_cases, "invoice", {
      invoice_number: "invoice_number",
    }),
    collection_case_events: year.collection_decisions,
    pending_operations: year.sponsors,
  };
  const rpcs = {
    behandlingshistorik_sources: {
      entries: year.entries,
      audit: year.audit,
      rattelse: year.rattelse,
    },
    behandlingshistorik_decisions: year.decisions,
  };
  return generateBehandlingshistorik(
    client(tables, rpcs) as any,
    "company-1",
    { periodId: "period-1", ...year.params },
    {
      globalClient: client({ audit_log: year.global_audit }, {}) as any,
      resolveUserLabels: async (ids: string[]) =>
        new Map(
          ids
            .filter((id) => id !== "user-2")
            .map((id) => [id, `${id}@example.se`]),
        ),
      appVersion: "abc1234",
      now: new Date("2026-08-21T12:00:00.000Z"),
    },
  );
};

export const sheets = (value: BehandlingshistorikReport) =>
  behandlingshistorikSheetSpecs(value).map((spec) => ({
    name: spec.name,
    headers: spec.columns.map((c) => c.header),
    rows: spec.rows.map((row) => spec.mapRow(row)),
  }));

export const collate = (values: string[]) =>
  [...values].sort((a, b) => a.localeCompare(b));

export const versions = (policy: string | null) => [
  parseGrantPolicyVersion(policy),
  approvalDoorOf(policy),
];
