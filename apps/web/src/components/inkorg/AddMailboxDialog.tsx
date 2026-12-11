"use client";

import type { ComponentType, ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of the Kivra and Billo rows of Accounted's src/components/inkorg/AddMailboxDialog.tsx (documents.web.01), for
 * the Kopplingar section (ConnectionsSettingsContent, tenancy.delta.06). `useDigitalMailboxes` answers what a failed
 * read of the providers answers, so the section offers neither row (it shows them only once the read says this
 * deployment receives from the provider); the rows render nothing. documents replaces this file with the port of the
 * whole dialog. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type DigitalMailboxProviderId = "kivra" | "billo";

/** The provider read's answer (lib/inkorg/digital-mailbox), as far as the Kopplingar section reads it. */
export interface DigitalProviderAnswer {
  available: { receive: boolean };
  [field: string]: unknown;
}

type DigitalState =
  | { status: "loading" }
  | {
      status: "ready";
      providers: Record<DigitalMailboxProviderId, DigitalProviderAnswer>;
    }
  | { status: "failed" };

type DigitalSlot =
  | { status: "loading" }
  | { status: "failed" }
  | { status: "ready"; answer: DigitalProviderAnswer };

/**
 * What a Kivra or Billo row hands the frame that lays it out: this dialog's
 * list row, or a connection row on Inställningar › Kopplingar. The row owns
 * the state, the buttons and the dialogs; the frame only places them.
 */
export interface DigitalMailboxRowFrameProps {
  door: DigitalMailboxProviderId;
  /** The mailbox's state in one line (read, waiting, loading, a failed read); absent while nothing reads it. */
  status?: ReactNode;
  /** The mailbox is read into the Inkorg. */
  connected?: boolean;
  /** Lines under the state: Billo's scanning address, the last failure. */
  notes?: ReactNode;
  /** The sending switch. */
  extra?: ReactNode;
  /** The row's buttons. */
  children?: ReactNode;
}

export interface DigitalRowProps {
  slot: DigitalSlot;
  onConnection: (connection: unknown) => void;
  reload: () => void;
  Row?: ComponentType<DigitalMailboxRowFrameProps>;
  connectVariant?: "default" | "outline";
  connectLabel?: string;
  receiveOnly?: boolean;
}

const noop = () => {};

export function useDigitalMailboxes(
  _enabled = true,
  _options: { companyMailbox?: boolean } = {},
): {
  state: DigitalState;
  rowProps: (
    provider: DigitalMailboxProviderId,
  ) => Pick<DigitalRowProps, "slot" | "onConnection" | "reload">;
} {
  markPortStub(
    "src/components/inkorg/AddMailboxDialog.tsx:useDigitalMailboxes",
  );
  const state: DigitalState = { status: "failed" };
  return {
    state,
    rowProps: () => ({ slot: state, onConnection: noop, reload: noop }),
  };
}

export function KivraRow(_props: DigitalRowProps) {
  markPortStub("src/components/inkorg/AddMailboxDialog.tsx:KivraRow");
  return null;
}

export function BilloRow(_props: DigitalRowProps) {
  markPortStub("src/components/inkorg/AddMailboxDialog.tsx:BilloRow");
  return null;
}
