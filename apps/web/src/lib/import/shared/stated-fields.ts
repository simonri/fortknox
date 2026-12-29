/**
 * What a row states about the party's type: 'type' when its type cell names
 * one, 'business' when the cell says only that the party is a company (a word
 * like Företag, a no in a private-person column), null when it says nothing.
 * Read from the file by the API (api.sie.shared).
 */
export type TypeStated = "type" | "business" | null;
