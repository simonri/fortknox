/**
 * The enable-banking settings panel's and account picker's browser reads that ran through supabase-js
 * (banking.web.07). Each resolves the `{ data, error }` pair the PostgREST query resolved to, so the ported
 * components keep their branches; the API scopes them as bank_connections_select scoped them (the caller's
 * companies), and the active-company reads to the active company (api.open_banking.panel_reads).
 *
 * - fetchBankConnections: the panel's `bank_connections.select('*')` for the company, newest first.
 * - fetchEnableBankingConnections: the same rows as the panel lists them, without the Open Payments connections (its
 *   `.eq('aggregator', 'enable_banking')`): those are listed and handled by their own section.
 * - fetchUserCompanyConnections: the live connections in every company of the caller of this provider (the same-bank
 *   warning).
 * - fetchBankConnectionCompany: the OAuth callback's owner lookup of one connection.
 * - fetchBookedCoverage: the picker's newest posted verifikat date and earliest completed SIE import start.
 * - fetchLatestImportedDate: the picker's latest-import probe (the connection and the rows it superseded).
 *
 * A network failure or a non-2xx answer resolves with `error` set, as supabase-js resolved (never rejected).
 */

import { apiFetch } from "@/lib/extensions/api-fetch";
import type { BankConnection } from "@/types";

export interface PanelReadError {
  message: string;
}

export interface PanelRead<T> {
  data: T | null;
  error: PanelReadError | null;
}

async function read<T>(path: string): Promise<PanelRead<T>> {
  try {
    const res = await apiFetch(path);
    const body = (await res.json().catch(() => null)) as
      | (T & { error?: string })
      | null;
    if (!res.ok || !body) {
      return {
        data: null,
        error: { message: body?.error ?? `HTTP ${res.status}` },
      };
    }
    return { data: body, error: null };
  } catch (e) {
    return {
      data: null,
      error: { message: e instanceof Error ? e.message : String(e) },
    };
  }
}

async function dataRead<T>(path: string): Promise<PanelRead<T>> {
  const { data, error } = await read<{ data: T }>(path);
  return { data: data?.data ?? null, error };
}

export function fetchBankConnections(): Promise<PanelRead<BankConnection[]>> {
  return dataRead<BankConnection[]>("/bank-connections");
}

export async function fetchEnableBankingConnections(): Promise<
  PanelRead<BankConnection[]>
> {
  const { data, error } =
    await dataRead<Array<BankConnection & { aggregator?: string }>>(
      "/bank-connections",
    );
  return {
    data: data?.filter((c) => c.aggregator !== "open_payments") ?? null,
    error,
  };
}

export interface UserCompanyConnectionRow {
  bank_name: string;
  company_id: string;
  session_id: string | null;
  status: string;
}

export function fetchUserCompanyConnections(): Promise<
  PanelRead<UserCompanyConnectionRow[]>
> {
  return dataRead<UserCompanyConnectionRow[]>(
    "/bank-connections/user-companies",
  );
}

export async function fetchBankConnectionCompany(
  connectionId: string,
): Promise<PanelRead<{ company_id: string | null }>> {
  return read<{ company_id: string | null }>(
    `/bank-connections/${encodeURIComponent(connectionId)}/company`,
  );
}

export interface BookedCoverage {
  last_booked_date: string | null;
  sie_coverage_start: string | null;
}

export function fetchBookedCoverage(): Promise<PanelRead<BookedCoverage>> {
  return read<BookedCoverage>("/bank-connections/booked-coverage");
}

export function fetchLatestImportedDate(
  connectionId: string,
): Promise<PanelRead<{ date: string | null }>> {
  return read<{ date: string | null }>(
    `/bank-connections/${encodeURIComponent(connectionId)}/latest-import`,
  );
}
