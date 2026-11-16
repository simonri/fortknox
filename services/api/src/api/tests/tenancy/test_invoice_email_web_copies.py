"""Drift guard for apps/web/src/lib/email/invoice-templates.ts, the settings UI's copy of the mailer's values.

In Accounted the settings UI's default body and signoff referenced LABELS.bodyInvoice and LABELS.sincerely directly,
and the placeholder keys were the same constant the mailer used, so they could not drift. The templates now live in
api.mailer.invoice_templates and the settings UI in apps/web, so the web file spells the values out. This reads them
from its source and compares them with the mailer's LABELS and INVOICE_EMAIL_PLACEHOLDER_KEYS. The subject and
greeting are functions in LABELS; their placeholder form is the function applied to the placeholder tokens.
"""

import re
from pathlib import Path

from api.mailer.invoice_templates import INVOICE_EMAIL_PLACEHOLDER_KEYS, LABELS

WEB_COPY = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "lib" / "email" / "invoice-templates.ts"


def _source() -> str:
  return WEB_COPY.read_text(encoding="utf-8")


def _web_placeholder_keys() -> list[str]:
  match = re.search(r"export const INVOICE_EMAIL_PLACEHOLDER_KEYS = \[(.*?)\] as const;", _source(), re.DOTALL)
  assert match is not None, "INVOICE_EMAIL_PLACEHOLDER_KEYS is not declared as a string array literal"
  return re.findall(r'"([^"]*)"', match.group(1))


def _web_default_texts() -> dict[str, dict[str, str]]:
  match = re.search(r"export const INVOICE_EMAIL_DEFAULT_TEXTS = \{(.*?)\n\} as const;", _source(), re.DOTALL)
  assert match is not None, "INVOICE_EMAIL_DEFAULT_TEXTS is not declared as an object literal"
  texts: dict[str, dict[str, str]] = {}
  for lang, block in re.findall(r"^  (\w+): \{(.*?)^  \},", match.group(1), re.DOTALL | re.MULTILINE):
    texts[lang] = dict(re.findall(r'^    (\w+): "([^"]*)",', block, re.MULTILINE))
  return texts


def test_the_web_placeholder_keys_are_the_mailers() -> None:
  assert _web_placeholder_keys() == list(INVOICE_EMAIL_PLACEHOLDER_KEYS)


def test_the_web_default_texts_are_the_mailers_labels() -> None:
  expected = {
    lang: {
      "subject": LABELS[lang].subject_from(LABELS[lang].doc_invoice, "{fakturanummer}", "{företag}"),
      "greeting": LABELS[lang].greeting("{förnamn}"),
      "body": LABELS[lang].body_invoice,
      "signoff": LABELS[lang].sincerely,
    }
    for lang in ("sv", "en")
  }
  assert _web_default_texts() == expected
