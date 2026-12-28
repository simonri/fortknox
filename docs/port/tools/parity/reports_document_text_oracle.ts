/**
 * Oracle for the text of the systemdokumentation and semesterskuld documents (record_reports_document_text.py): the strings the
 * templates hand react-pdf, in document order, without laying out pages.
 */
import type { ReactElement, ReactNode } from "react";
import { SemesterskuldPDF } from "@/lib/reports/semesterskuld-pdf-template";
import {
  buildSystemdokumentation,
  type SystemdokumentationFacts,
} from "@/lib/reports/systemdokumentation";
import { SystemdokumentationPDF } from "@/lib/reports/systemdokumentation-pdf-template";

type Printed = {
  title: string;
  author?: string;
  subject: string;
  text: string[];
};

function strings(node: ReactNode): string[] {
  if (node === null || node === undefined || typeof node === "boolean")
    return [];
  if (typeof node === "string" || typeof node === "number")
    return [String(node)];
  if (Array.isArray(node)) return node.flatMap(strings);
  const { type, props } = node as ReactElement<Record<string, any>>;
  if (typeof type === "function") return strings((type as any)(props));
  if (props.render)
    return strings(props.render({ pageNumber: 1, totalPages: 1 }));
  return strings(props.children);
}

function printed(document: ReactElement): Printed {
  const { title, author, subject } = document.props as Printed;
  return { title, author, subject, text: strings(document) };
}

export function systemdokumentationText(
  facts: Omit<SystemdokumentationFacts, "labels"> & {
    labels: Record<string, string>;
  },
) {
  const labels = new Map(Object.entries(facts.labels));
  return printed(
    SystemdokumentationPDF({
      report: buildSystemdokumentation({ ...facts, labels }),
    }),
  );
}

export function semesterskuldText(
  report: never,
  check: never,
  company: { name: string; org_number: string | null },
) {
  return printed(SemesterskuldPDF({ report, check, company }));
}
