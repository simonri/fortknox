import { INTAKE_SOURCE_IDS, type IntakeSourceId } from "@/lib/intake/sources";

/**
 * Stub of the read-path types of Accounted's src/lib/intake/arrivals.ts (documents.api.07): what GET
 * /documents/{id}/arrivals answers, for the web copy of arrival-display.ts and InboxArrivalProvenance
 * (integrations_core.web.06). The rest of arrivals.ts is server code and stays with documents, which ports the
 * route and drops this note.
 */

/**
 * The canonical door ids, spelled once in src/lib/intake/sources.ts. The
 * column is unconstrained in SQL, so the list is the contract.
 */
export const ARRIVAL_SOURCES = INTAKE_SOURCE_IDS;
export type ArrivalSource = IntakeSourceId;

export type ArrivalOutputKind =
  | "document"
  | "inbox_item"
  | "transaction"
  | "journal_entry";
export type ArrivalOutputRole =
  | "attachment"
  | "body"
  | "xml"
  | "rendering"
  | "row"
  | "entry";

/** What a reader (the Inkorg, an agent) gets for one arrival. */
export interface ArrivalSummary {
  id: string;
  source: string;
  received_at: string;
  sender: Record<string, unknown>;
  subject: string | null;
  message_text: string | null;
  fetched_by: Record<string, unknown>;
  has_original: boolean;
  original_mime: string | null;
  original_size: number | null;
  original_file_name: string | null;
  /** Short-lived signed URL of the original, when one was asked for and could be made. */
  original_url: string | null;
  /**
   * Headers every request to original_url must carry: the signed token when
   * the URL is served from this app's origin, where no token rides in a URL;
   * empty for a raw signed Storage URL and when there is no URL. On every
   * summary made with toRequest (the agent and API doors), absent otherwise.
   */
  original_url_headers?: Record<string, string>;
  /** What this arrival produced, so a reader can tell the attachment from the mail body. */
  outputs: Array<{
    kind: ArrivalOutputKind;
    id: string;
    role: ArrivalOutputRole;
  }>;
}
