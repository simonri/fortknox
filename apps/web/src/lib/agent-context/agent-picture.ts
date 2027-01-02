// The types of Accounted's src/lib/agent-context/agent-picture.ts that the browser reads. The picture is built in the API:
// api.agent.context.agent_picture, behind GET /wiki/picture, /wiki/picture/activity and /wiki/picture/agent.
import type { ConnectionKind } from "@/lib/settings/mcp-connections";

/** A source or connection as the picture draws it. */
export type PictureLinkState =
  | "connected"
  | "needs_attention"
  | "not_connected"
  | "unknown";

export type PictureSourceKey =
  | "bank"
  | "skatteverket"
  | "bolagsverket"
  | "inbox"
  | "whatsapp"
  | "kivra"
  | "billo"
  | "gmail"
  | "stripe"
  | "pos"
  | "shopify"
  | "woocommerce"
  | "zettle";

export type PictureSourceGroupId =
  | "bank"
  | "authorities"
  | "documents"
  | "sales";

export interface PictureSource {
  /** Unique in the picture: the key, or the key and a record id. */
  id: string;
  /** Which source it is: the screen names it and picks its mark from this. */
  key: PictureSourceKey;
  /** A name the data carries (the bank, a venue); null when the screen names the source by its key. */
  name: string | null;
  /** What the data says about it: an account's name, the inbox address, a masked phone number. */
  detail: string | null;
  /** Bank accounts only: the last four characters of the account, never more. */
  tail: string | null;
  /** The inbox only: documents received through the address this calendar year; null when not counted. */
  count: number | null;
  state: PictureLinkState;
  /** When it last delivered, when that is stored. */
  last_delivered_at: string | null;
  /** A mark the data picks (a bank's logo under /logos/banks); null when the key decides. */
  logo: string | null;
  /** Where a press leads: where the source is managed, or connected. */
  href: string;
}

export interface PictureSourceGroup {
  id: PictureSourceGroupId;
  items: PictureSource[];
}

export interface PictureCounts {
  /** Verifikat in the books: posted, and posted then reversed. */
  vouchers: number | null;
  bank_rows: number | null;
  documents: number | null;
  customers: number | null;
  suppliers: number | null;
}

export type PictureCheckStatus = "agrees" | "attention" | "unknown";

/** One result of one check, as the check answered it. */
export interface PictureCheckLine {
  id: string;
  /** A check of the unexplained queue (lib/unexplained CHECK_IDS), or `bank_feed` for the report data status. */
  check_id: string;
  /** The check's own name; null for `bank_feed`, which the screen names. */
  name_sv: string | null;
  name_en: string | null;
  /** What the result is about when the check has several: a bank account, a momsperiod. */
  subject: string | null;
  /** A bank account's result only: the last four characters of the account, so two accounts with one name read apart. */
  subject_tail: string | null;
  status: PictureCheckStatus;
  /** attention only: the difference as the check gives it, in `unit`. */
  difference: number | null;
  unit: "SEK" | "count" | null;
  /** attention only: how many things there are to look at. */
  things: number | null;
  /** The date the comparison holds at, or the instant the source was last read. */
  as_of: string | null;
  /** attention only: the screen where it is handled. */
  href: string | null;
  /** unknown only: the check's typed reason, when it gave one. */
  reason_code: string | null;
}

export interface PictureChecks {
  read_at: string;
  lines: PictureCheckLine[];
  counts: Record<PictureCheckStatus, number>;
  /** Results the queue left out of its list (they are counted above). */
  truncated: number;
  /** True when the unexplained queue could not be read: its checks are missing from `lines`. */
  queue_unavailable: boolean;
}

export interface PictureKnowledge {
  /** How many knowledge items the company's agent gets today (lib/agent-skills/knowledge-list.ts); null when it could not be read. */
  items: number | null;
  /** Those items, by id: the folders tell what the agent gets from what else exists with them. Null when it could not be read. */
  active: string[] | null;
}

/** What waits on the company's people: questions to answer and proposals to approve, across every agent. */
export interface PictureWaiting {
  /** Open questions; 0 for a company without the question list. */
  questions: number;
  /** Proposals that wait for approval. */
  proposals: number;
}

export interface PictureCompany {
  name: string | null;
  /** What waits on the company's people, as Hem and the menu count it; null when it was not counted. */
  waiting: PictureWaiting | null;
  counts: PictureCounts;
  /** Active remembered facts; null when the count could not be read. */
  memory_facts: number | null;
  knowledge: PictureKnowledge;
  /** null when no check could be read at all. */
  checks: PictureChecks | null;
}

export interface PictureActorActivity {
  calls_today: number;
  last_call_at: string | null;
}

/** How many questions a stager asked and how many proposals it prepared. */
export interface PictureWorkCount {
  questions: number;
  proposals: number;
}

/**
 * What the company's connections did for it today, from the question list
 * and the staged operations: counts by who staged the row, never what a
 * question or a proposal says. A row that names a connection by id is
 * counted under that id; a row that carries a label and no id under the
 * label. Which card a count belongs to is worked out in agent-cards.ts.
 */
export interface PictureWork {
  by_connection: Record<string, PictureWorkCount>;
  by_label: Record<string, PictureWorkCount>;
}

/** What the agents did, from the tool call log: counts and times, never which records were read. */
export interface PictureActivity {
  /** The server's clock when the log was read. */
  now: string;
  /** The Stockholm calendar day the counts cover. */
  day: string;
  /** Per connection (api key id). A connection with no row here made no call the read reached. */
  actors: Record<string, PictureActorActivity>;
  /** True when the day held more calls than were read: the counts are then lower bounds. */
  capped: boolean;
  /** Active remembered facts right now, so a fact saved while the picture is open shows; null when the count could not be read. */
  memory_facts: number | null;
  /** The questions asked and the proposals prepared that day, by stager; null when they could not be read. */
  work: PictureWork | null;
}

/** One connection: an api key. */
export interface PictureAgent {
  /** The connection's id (the api key's). */
  id: string;
  kind: ConnectionKind;
  /** A hand-made key's own name or a partner's name; null when the screen names the client by its kind. */
  name: string | null;
  /** The service account the connection belongs to, by its name; null for a person's connection. */
  service_account: string | null;
  last_used_at: string | null;
  calls_today: number;
  last_call_at: string | null;
  /** When the connection was made. */
  connected_at: string;
  /** The signed-in person's own connection. */
  is_own: boolean;
  /** Whose a colleague's connection is (full name, else e-mail); null for the person's own, for a service account's, and when the name could not be read. */
  owner_name: string | null;
  /**
   * True for a connection made in another company that reaches this one;
   * absent for one made here. Such a key is used in its other companies
   * too, so when the key was last used is not this company's to say:
   * `last_used_at` is null, and what it did here is read from this
   * company's own calls alone.
   */
  elsewhere?: true;
}

/**
 * One card of the agents column: a product (every connection the screen
 * names by the same kind), a connection with a name of its own, or a service
 * account (agent-cards.ts).
 */
export interface PictureAgentCard {
  /** Unique among the cards: the kind, `key:` and the connection's id, or `account:` and the service account's id. */
  id: string;
  kind: ConnectionKind;
  /** The name of a card that is one named connection; null when the screen names the card by its kind or by its account. */
  name: string | null;
  /** The service account the card stands for, by its name; null otherwise. */
  service_account: string | null;
  /** The connections behind the card, the one that worked last first. */
  connections: PictureAgent[];
  /** The labels only this card's connections write in the records: a row that carries such a label and no id belongs to the card. */
  labels: string[];
}

export interface PictureAgents {
  /** The cards, the ones that worked last first. */
  list: PictureAgentCard[];
  /** Cards past the listed ones. */
  more: number;
  /**
   * Live connections that reach the company and that the person may not
   * list: other people's, and service accounts' the person cannot read. A
   * number and nothing else about them. null when they could not be counted.
   */
  others: number | null;
  /** null when the tool call log could not be read: the counts above are then 0 and mean nothing. */
  activity: PictureActivity | null;
}

export interface AgentPicture {
  generated_at: string;
  sources: PictureSourceGroup[];
  company: PictureCompany;
  /** null when the connections could not be read. */
  agents: PictureAgents | null;
}
