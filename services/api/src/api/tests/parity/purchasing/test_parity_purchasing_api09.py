"""Parity of purchasing.api.09 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api09.py): what the
duplicate warnings say (lib/supplier-invoices/duplicate-sentences.ts, which has no test of its own in Accounted), and its
texts against the web's messages."""

import json
from pathlib import Path
from typing import Any, Literal

import pytest
from api.supplier_invoices.duplicate_sentences import _TEXTS, reused_reference_text

MESSAGES = Path(__file__).resolve().parents[7] / "apps" / "web" / "src" / "messages"


def test_the_reused_reference_text_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(reused_reference_text, parity_fixture("purchasing/reused_reference_text.expected.json.gz"))


@pytest.mark.parametrize("locale", ["sv", "en"])
def test_the_texts_are_the_webs_messages(locale: Literal["sv", "en"]) -> None:
  messages = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))["supplier_invoice_editor"]
  texts = _TEXTS[locale]
  invoice = f"{{kind, select, arrival {{{texts.invoice_by_arrival}}} other {{{texts.invoice}}}}}"
  voucher = f"{{voucher, select, none {{}} other {{{texts.voucher}}}}}"
  assert texts.reuse.replace("{invoice}", invoice).replace("{voucher}", voucher) == messages["reference_reuse_line"]
  assert texts.twin.replace("{invoice}", invoice).replace("{voucher}", voucher) == messages["reference_twin_line"]
  assert f"{{date, select, none {{{texts.paid}}} other {{{texts.paid_on}}}}}" == messages["duplicate_payment_paid"]
  assert texts.in_payment == messages["duplicate_payment_in_payment"]
  assert texts.partly_paid == messages["duplicate_payment_partly_paid"]
  assert texts.unpaid == messages["duplicate_payment_unpaid"]
