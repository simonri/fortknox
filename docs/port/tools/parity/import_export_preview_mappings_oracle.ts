/**
 * Where Accounted books an SIE file's accounts and what its preview says about them, for the Python port
 * (import_export.api.12). record_import_export_preview_mappings.py records it.
 */

import { parseSIEFile } from "@/lib/import/sie-parser";
import {
  onlyUsedSIEMappings,
  remappedSIEAccounts,
  remappedSIEAccountsText,
  suggestSIEMappings,
} from "@/lib/import/sie-preview-mappings";

type Args = Parameters<typeof suggestSIEMappings>;

export function decide(
  content: string,
  targets: Args[1],
  stored: Args[2],
  narrow: boolean,
): unknown {
  const parsed = parseSIEFile(content);
  const accounts = parsed.accounts.filter(
    (account) => !account.number.startsWith("0"),
  );
  const decided = suggestSIEMappings(
    parsed,
    targets,
    stored,
    narrow ? accounts : undefined,
  );
  const remapped = remappedSIEAccounts(parsed, decided.mappings);
  return {
    ...decided,
    onlyUsed: onlyUsedSIEMappings(parsed, decided.mappings).map(
      (mapping) => mapping.sourceAccount,
    ),
    remapped,
    text: remappedSIEAccountsText(remapped, 3),
  };
}
