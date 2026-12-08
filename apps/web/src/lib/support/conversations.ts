import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/support/conversations.ts (workspace.api.01): PostHog Support conversations, which
 * SupportLink (web_shell.web.03) reads. SupportLink renders on error pages and empty states, so what it calls on
 * mount and on open must not throw: `conversationsAvailable()` answers false, which is Accounted's own path for an
 * install without PostHog (analytics off, self-hosted): the dialog opens on the mail form and asks for no tickets.
 * Every other function is only reached when conversations are available, and throws. The workspace module replaces
 * this file with the port and closes its rows in stubs/web_shell.csv.
 */
export type TicketStatus = "new" | "open" | "pending" | "on_hold" | "resolved";

export interface TicketSummary {
  id: string;
  status: TicketStatus;
  lastMessage: string | null;
  lastMessageAt: string | null;
  createdAt: string;
  messageCount: number;
  unreadCount: number;
}

export interface ThreadMessage {
  id: string;
  text: string;
  from: "me" | "support";
  authorName: string | null;
  createdAt: string;
}

export interface Thread {
  ticketId: string;
  status: TicketStatus;
  messages: ThreadMessage[];
  unreadCount: number;
}

export type OpenMode = "reply" | "read";

const SOURCE = "src/lib/support/conversations.ts";

export function isResolved(_status: TicketStatus): boolean {
  throw new PortStub(`${SOURCE}:isResolved`);
}

export function displayStatus(
  _status: TicketStatus,
  _messages: readonly Pick<ThreadMessage, "from">[],
): TicketStatus {
  throw new PortStub(`${SOURCE}:displayStatus`);
}

export function sortByActivity(_tickets: TicketSummary[]): TicketSummary[] {
  throw new PortStub(`${SOURCE}:sortByActivity`);
}

export function pickTicketToOpen(
  _tickets: TicketSummary[],
  _currentId?: string | null,
): { ticket: TicketSummary; mode: OpenMode } | null {
  throw new PortStub(`${SOURCE}:pickTicketToOpen`);
}

/** Non-throwing: answers false, Accounted's answer without PostHog (the mail form). */
export function conversationsAvailable(): boolean {
  markPortStub(`${SOURCE}:conversationsAvailable`);
  return false;
}

/**
 * Non-throwing: resolves false at once, as Accounted's does with analytics off (no PostHog to wait for), so the dialog
 * opens on the mail form (web_shell.delta.02).
 */
export async function whenConversationsReady(_options?: {
  timeoutMs?: number;
  startGraceMs?: number;
  pollMs?: number;
}): Promise<boolean> {
  markPortStub(`${SOURCE}:whenConversationsReady`);
  return false;
}

export type StartView =
  | { view: "compose" }
  | { view: "list" }
  | { view: "thread"; ticketId: string };

export function startView(_tickets: TicketSummary[]): StartView {
  throw new PortStub(`${SOURCE}:startView`);
}

/**
 * Verbatim: SupportLink calls it on every render. With conversations unavailable the list is empty, so the stubbed
 * isResolved is never reached.
 */
export function splitByStatus(tickets: TicketSummary[]): {
  open: TicketSummary[];
  resolved: TicketSummary[];
} {
  return {
    open: tickets.filter((t) => !isResolved(t.status)),
    resolved: tickets.filter((t) => isResolved(t.status)),
  };
}

export function currentTicketId(): string | null {
  throw new PortStub(`${SOURCE}:currentTicketId`);
}

export async function listTickets(): Promise<TicketSummary[]> {
  throw new PortStub(`${SOURCE}:listTickets`);
}

export async function loadThread(_ticketId: string): Promise<Thread | null> {
  throw new PortStub(`${SOURCE}:loadThread`);
}

export async function replyInThread(
  _ticketId: string,
  _text: string,
): Promise<{ ticketId: string } | null> {
  throw new PortStub(`${SOURCE}:replyInThread`);
}

export async function markThreadRead(_ticketId: string): Promise<void> {
  throw new PortStub(`${SOURCE}:markThreadRead`);
}

export function totalUnread(_tickets: TicketSummary[]): number {
  throw new PortStub(`${SOURCE}:totalUnread`);
}
