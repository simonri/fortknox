/**
 * The rule of Accounted's scripts/checks/swedish-ui-literal.mjs, for the tests that check the English locale shows
 * no Swedish: true when `text` reads as Swedish prose rather than code or English.
 */
const SWEDISH_LETTERS = /[åäöÅÄÖ]/;
const SWEDISH_WORDS =
  /(?:^|[^\p{L}\p{N}_])(?:och|eller|inte|ej|alla|att|som|ska|ingen|inga|konto|konton|sida|sidan|visar|av|kunde|finns|spara|avbryt)(?=$|[^\p{L}\p{N}_])/iu;
const CODE_TOKEN = /^\S*[./:_#@=\\]\S*$/;

export function looksSwedish(text: string): boolean {
  const trimmed = text.trim();
  if (!/\p{L}{2}/u.test(trimmed) || CODE_TOKEN.test(trimmed)) return false;
  return SWEDISH_LETTERS.test(trimmed) || SWEDISH_WORDS.test(trimmed);
}
