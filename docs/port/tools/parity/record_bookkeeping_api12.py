"""Re-record bookkeeping.api.12's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  .venv/bin/python docs/port/tools/parity/record_bookkeeping_api12.py   # writes the *.expected.json.gz files

Covers, through bookkeeping_api12_oracle.ts: document-service.ts' detectFileMagic, validateDocumentMagicBytes (strict and
with the receipt-image allowance), resolveStoredMimeType and validateDocumentFile over seeded byte strings (every
signature, truncated and shifted ones, PDF preambles around the 1 KB window, ISO-BMFF brands, Office containers, CSV,
XML/XHTML/HTML and JSON shapes with BOMs, NUL bytes and invalid UTF-8) and every declared type the archive knows;
buildDocumentStoragePath (sanitizeFileName) over awkward names (non-ASCII, astral characters, dots, long names);
isArchivedForOwnJournalEntry over rows whose id is the Python port's deterministic id, so the persisted id derivation
is pinned; storage-proxy.ts' resolveUpstreamStorageUrl, toSameOriginStorageRequest, storageTokenFromAuthorization, inlineSafeMimeType and
documentKeyFromProxyPath over the evil-path list and real keys; packToLibraryRow over the whole pack catalogue; and the
documents-owned values copied as stubs. The inputs are seeded, so a re-record against the same Accounted commit
reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "services/api/src"))

from record_bookkeeping_invoice_lines import record

ORACLE = "parity:bookkeeping_api12_oracle.ts"
RULES = "src/lib/rules/model.ts"
SEED = 20261117

DECLARED = (
  "application/pdf",
  "image/jpeg",
  "image/png",
  "image/webp",
  "image/heic",
  "image/heif",
  "image/gif",
  "image/svg+xml",
  "application/xhtml+xml",
  "application/xml",
  "text/xml",
  "text/html",
  "application/json",
  "text/csv",
  "application/rtf",
  "text/rtf",
  "application/msword",
  "application/vnd.ms-excel",
  "application/vnd.ms-powerpoint",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/vnd.oasis.opendocument.text",
  "application/vnd.oasis.opendocument.spreadsheet",
  "application/vnd.oasis.opendocument.presentation",
  "application/octet-stream",
  "application/zip",
  "",
)


def _ftyp(brand: bytes) -> bytes:
  return b"\x00\x00\x00\x10ftyp" + brand + b"\x00\x00\x00\x00"


SAMPLES: list[bytes] = [
  b"",
  b"%PD",
  b"%PDF",
  b"%PDF-",
  b"%PDF-1.4\nx\n%%EOF\n",
  b"\n%PDF-1.7",
  b"\xef\xbb\xbf%PDF-1.4",
  b"x" * 1019 + b"%PDF-1.4",
  b"x" * 1020 + b"%PDF-1.4",
  b"x" * 1024 + b"%PDF-1.4",
  b"x" * 1025 + b"%PDF-1.4",
  b"\x89PNG\r\n\x1a\n",
  b"\x89PN",
  b"\n\x89PNG\r\n\x1a\n",
  b"\xff\xd8\xff\xe0\x00\x10JFIF",
  b"\xff\xd8\xff",
  b"\xff\xd8\xff\xfe%PDF-1.4 hidden",
  b"\xff\xd8",
  b"RIFF\x00\x00\x00\x00WEBPVP8 ",
  b"RIFF\x00\x00\x00\x00WAVE",
  _ftyp(b"heic"),
  _ftyp(b"heix"),
  _ftyp(b"hevc"),
  _ftyp(b"mif1"),
  _ftyp(b"msf1"),
  _ftyp(b"isom"),
  _ftyp(b"qt  "),
  b"PK\x03\x04[Content_Types].xml word/document.xml",
  b"PK\x03\x04[Content_Types].xml xl/workbook.xml",
  b"PK\x03\x04[Content_Types].xml ppt/presentation.xml",
  b"PK\x03\x04mimetypeapplication/vnd.oasis.opendocument.text",
  b"PK\x03\x04mimetypeapplication/vnd.oasis.opendocument.spreadsheet",
  b"PK\x03\x04random.txt",
  b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
  b"{\\rtf1\\ansi Hej}",
  b"{\\rt",
  b"{\\rtx",
  b"datum;belopp\n2026-01-01;100",
  b"a,b\r\n1,2",
  b"a\tb",
  b"no separators here",
  b"a;b\x00c",
  b"\xff\xfe;bad utf8",
  b'<?xml version="1.0"?><Invoice/>',
  b"\xef\xbb\xbf  <?xml version='1.0'?>",
  b"<Invoice xmlns='urn:x'/>",
  b"<1bad/>",
  b"<!DOCTYPE html><html></html>",
  b"<!doctype HTML>",
  b"<HTML>",
  b"\xef\xbb\xbf\n\t <html>",
  b"\xe2\x80\xa8<html>",
  b"<div>x</div>",
  b'{"a": 1}',
  b"[1, 2]",
  b"\xef\xbb\xbf{}",
  b'"string"',
  b"42",
  b"null",
  b"NaN",
  b"[NaN]",
  b"[Infinity]",
  b'{"a":',
  b" \n[]",
  b"just some text",
]


def _bytes(data: bytes) -> list[int]:
  return list(data)


NAMES = (
  "kvitto.pdf",
  "Kvitto å ä ö.pdf",
  "Leverantör faktura.pdf",
  "faktura 2026-05.pdf",
  ".hidden",
  "noext",
  "a.b.c.tar.gz",
  "__x__.pdf",
  "😀.pdf",
  "kvitto.p😀f",
  "x" * 150 + ".pdf",
  "...",
  "a..b",
  "_",
  "",
  "ÅÄÖ",
  "mix_ed-name.v2.PDF",
)

PROXY_PATHS = (
  "upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf",
  "sign/documents/co-1/user-1/kvitto.pdf",
  "public/documents/a.pdf",
  "sign/avatars/a.png",
  "sign/documents/",
  "sign/documents/../bucket/x",
  "list/documents",
  "sign/documents/%2e%2e/avatars/x",
  "sign/documents/.%2e/avatars/x",
  "sign/documents/%2e./avatars/x",
  "sign/documents/%2E%2E/avatars/x",
  "sign/documents/a/../../avatars/x",
  "sign/documents/./x",
  "sign/documents/a//x",
  "sign/documents/a%5c..%5cavatars/x",
  "sign/documents/a\\..\\avatars/x",
  "sign/documents/a%2f..%2favatars/x",
  "sign/documents/%zz/x",
  "upload/sign/documents/%2e%2e/avatars/x",
  "sign/documents/co-1/user-1/faktura%20maj%20%C3%A5r.2026.pdf",
  "sign/documents/documents/co/u/a b.pdf",
  "sign/documents/x?y",
)
QUERIES = ("token=t", "download=", "", "download=x", "x=%7E*~ !", "token=&x=1", "%74oken=1&x=2")
TOKENS = ("eyJ.sig", "a+b/=~ å", "gnubok_sk_live", "gnubok_rt_1", "GNUBOK_x", "", None)
BEARERS = ("Bearer eyJ.sig", "bearer  x ", "BEARER x", "Bearer", "Bearer a b", "Basic x", "Bearer\tx", " Bearer x", "", None)


def main() -> None:
  from api.bookkeeping.document_content import deterministic_document_id

  rng = random.Random(SEED)
  record("magic", [[_bytes(s)] for s in SAMPLES], "api12_detect_file_magic.expected.json.gz", ORACLE)
  record(
    "validate",
    [[_bytes(s), d, allow] for s in SAMPLES for d in DECLARED if d for allow in (False, True)],
    "api12_validate_magic_bytes.expected.json.gz",
    ORACLE,
  )
  record("stored", [[_bytes(s), d or {"$undefined": True}] for s in SAMPLES for d in DECLARED], "api12_resolve_stored_mime_type.expected.json.gz", ORACLE)
  record(
    "fileCheck",
    [[size, d or {"$undefined": True}] for size in (0, 1, 10 * 1024 * 1024, 10 * 1024 * 1024 + 1) for d in DECLARED],
    "api12_validate_document_file.expected.json.gz",
    ORACLE,
  )
  record("storagePath", [["co-1", "user-1", name, 1700000000000] for name in NAMES], "api12_document_storage_path.expected.json.gz", ORACLE)
  own_cases: list[list[object]] = []
  for n in range(60):
    company = rng.choice(("co-1", "11111111-1111-4111-8111-111111111111", "bolag ÅÄÖ"))
    entry = rng.choice((f"je-{n}", "22222222-2222-4222-8222-222222222222", None))
    sha = f"{rng.getrandbits(256):064x}"
    good = deterministic_document_id(company, entry, sha) if entry else "x"
    row_id = good if rng.random() < 0.7 else deterministic_document_id(company + "x", entry or "y", sha)
    own_cases.append([company, {"id": row_id, "journal_entry_id": entry, "sha256_hash": sha}])
  record("ownJournalEntry", own_cases, "api12_is_archived_for_own_journal_entry.expected.json.gz", ORACLE)
  storages = ("https://pwxtzglxptnnvjrpixpg.supabase.co", "http://127.0.0.1:8100", "")
  record(
    "resolveUpstream",
    [[storage, path, query, "eyJ.sig"] for storage in storages for path in PROXY_PATHS for query in QUERIES]
    + [[storages[0], PROXY_PATHS[1], query, token] for query in QUERIES for token in TOKENS],
    "api12_resolve_upstream_storage_url.expected.json.gz",
    ORACLE,
  )
  urls = [
    f"{origin}/storage/v1/object/{path}?{query}"
    for origin in ("https://pwxtzglxptnnvjrpixpg.supabase.co", "https://other.example")
    for path in PROXY_PATHS[:8]
    for query in (
      "token=eyJ.sig",
      "token=eyJ.sig&download=",
      "x=1",
      "token=",
      "a=%zz&token=a+b%2B&&download=brev%20maj.eml&%74oken=2&to%zz=1",
    )
  ] + ["not a url", "https://pwxtzglxptnnvjrpixpg.supabase.co/storage/v1/object/sign/documents/a%20b.pdf?token=t#frag"]
  record(
    "sameOrigin",
    [[storage, app, url] for storage in storages[:1] + ("",) for app in ("https://app.accounted.se", "https://app.accounted.se/", "") for url in urls],
    "api12_to_same_origin_storage_request.expected.json.gz",
    ORACLE,
  )
  record("headerToken", [[h] for h in BEARERS], "api12_storage_token_from_authorization.expected.json.gz", ORACLE)
  record(
    "inlineSafe",
    [[m] for m in (None, "", "application/pdf", "APPLICATION/PDF; charset=x", " image/png ", "image/svg+xml", "text/html", "image/heif", "image/gif;x")],
    "api12_inline_safe_mime_type.expected.json.gz",
    ORACLE,
  )
  record("proxyKey", [[p] for p in PROXY_PATHS], "api12_document_key_from_proxy_path.expected.json.gz", ORACLE)
  record("packRows", [[]], "api12_pack_rows.expected.json.gz", ORACLE)
  record("ownerValues", [[]], "api12_owner_values.expected.json.gz", ORACLE)
  accounts = ("1930", "1940", "1999", "1900", "6540", "3001", "2440", "19", "19300", "١٩٣٠", "19３0", "")
  record("ruleDirection", [[d, c] for d in accounts for c in accounts], "api12_rule_direction.expected.json.gz", RULES)
  record(
    "ruleThen",
    [
      [{"debit_account": d, "credit_account": c, "vat_treatment": v, "category": None}]
      for d in accounts[:7]
      for c in accounts[:7]
      for v in (None, "", "standard_25")
    ],
    "api12_rule_then.expected.json.gz",
    RULES,
  )
  record(
    "ruleOrigin", [[s] for s in ("user_approved", "auto_learned", "sie_import", "sni_default", "other", None)], "api12_rule_origin.expected.json.gz", RULES
  )
  record("ruleStep", [[m] for m in ("proposed", "propose", "auto", "paused", "other")], "api12_rule_step.expected.json.gz", RULES)
  record(
    "hitsUntilAuto",
    [[{"occurrence_count": o, "corrections": c}] for o in (0, 2, 3, 5, 8) for c in (0, 1, 3, 9)],
    "api12_hits_until_auto.expected.json.gz",
    RULES,
  )


if __name__ == "__main__":
  main()
