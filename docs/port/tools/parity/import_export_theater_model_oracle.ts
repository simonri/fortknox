/**
 * What Accounted's import theater draws of an SIE file, for the Python port (import_export.api.12).
 * record_import_export_theater_model.py records it.
 */

import { parseSIEFile } from "@/lib/import/sie-parser";
import { buildTheaterModel } from "@/lib/import/theater-model";

export function theater(content: string): unknown {
  return buildTheaterModel(parseSIEFile(content));
}
