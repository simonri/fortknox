// Port of Accounted's src/lib/formation/documents/catalog.ts. Web copy (services/api has api/corporate/formation/documents/catalog.py).
/**
 * The formation package's catalogue without the builders: which documents
 * exist, in which formats, and when each applies. The package
 * page lists the documents from this.
 */

import { type FormationAnswers, founders } from "../answers";

export const FORMATION_DOCUMENT_SLUGS = [
  "verksamt",
  "bolagsordning",
  "stiftelseurkund",
  "styrelseprotokoll",
  "aktiebok",
  "skatteverket",
  "bank",
  "aktieagaravtal",
] as const;
export type FormationDocumentSlug = (typeof FORMATION_DOCUMENT_SLUGS)[number];

export type FormationDocumentFormat = "pdf" | "docx";

export interface FormationCatalogEntry {
  slug: FormationDocumentSlug;
  formats: readonly FormationDocumentFormat[];
  available(answers: FormationAnswers): boolean;
}

const always = () => true;

export const FORMATION_CATALOG: readonly FormationCatalogEntry[] = [
  { slug: "verksamt", formats: ["pdf"], available: always },
  { slug: "bolagsordning", formats: ["pdf", "docx"], available: always },
  { slug: "stiftelseurkund", formats: ["pdf", "docx"], available: always },
  { slug: "styrelseprotokoll", formats: ["pdf", "docx"], available: always },
  { slug: "aktiebok", formats: ["pdf", "docx"], available: always },
  { slug: "skatteverket", formats: ["pdf"], available: always },
  { slug: "bank", formats: ["pdf"], available: always },
  // Only meaningful between two or more founders.
  {
    slug: "aktieagaravtal",
    formats: ["pdf", "docx"],
    available: (a) => founders(a).length >= 2,
  },
];
