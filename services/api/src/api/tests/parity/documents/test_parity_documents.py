"""Parity pins of documents.api.01 (recorded by docs/port/tools/parity/record_documents.py):

- core-receipt-matcher: the frozen key normalizer, the matching fold, calculateMerchantSimilarity (the 39 pairs of
  Accounted's tests and seeded variants), amountVarianceForMatch, calculateMatchConfidence, and the three chained
  over the 39 pairs as the matching engine scores a receipt against a bank row (documents_oracle.ts#matchScore);
- channel-context-notes' renderChannelContextNotes, the line appended to a supplier invoice's notes;
- filename-voucher-ref's parseVoucherRefFromFileName;
- classify.ts's buildClassifySystem (with the taxonomy), buildClassifyPrompt and contentHash;
- inbox-convert.ts's priced-item arithmetic (documents_oracle.ts#pricedInvoice): each line's line_total and
  vat_amount, and the invoice's subtotal, vat_amount and total. The seller-VAT fold between the two is bookkeeping's
  stub, so the folded cases wait for it (needs_stub).

The matcher's similarity, variance and confidence are doubles in the TS and floats in the port (scores, not money);
the adapters convert them at the boundary with money.from_double, which gives the digits JS printed.
"""

from decimal import Decimal
from typing import Any

from api.documents.channel_context_notes import render_channel_context_notes
from api.documents.classify.classify import CompanyIdentity, build_classify_prompt, build_classify_system, content_hash
from api.documents.core_receipt_matcher import (
  amount_agrees_for_match,
  amount_variance_for_match,
  calculate_match_confidence,
  calculate_merchant_similarity,
  normalize_for_match,
  normalize_merchant_name,
)
from api.documents.filename_voucher_ref import parse_voucher_ref_from_file_name
from api.money import from_double, round_ore, to_double
from api.operations.inbox_convert import document_vat_of_lines, fold_seller_vat, invoice_totals, price_line


def _score(v: float | None) -> Decimal | None:
  return None if v is None else from_double(float(v))


def _num(v: Any) -> float:
  return to_double(v)


def test_normalize_merchant_name_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_merchant_name, parity_fixture("documents/normalize_merchant_name.expected.json.gz"))


def test_normalize_for_match_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_for_match, parity_fixture("documents/normalize_for_match.expected.json.gz"))


def test_merchant_similarity_matches_the_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("documents/merchant_similarity.expected.json.gz")
  assert len(fixture.cases) >= 2 * 39
  assert_parity(lambda a, b: _score(calculate_merchant_similarity(a, b)), fixture)


def test_amount_variance_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda *args: _score(amount_variance_for_match(*args)), parity_fixture("documents/amount_variance.expected.json.gz"))


def test_amount_agrees_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(amount_agrees_for_match, parity_fixture("documents/amount_agrees.expected.json.gz"))


def _confidence(*args: Any) -> dict[str, Any]:
  date_variance, amount_variance, similarity, *tolerances = args
  out = calculate_match_confidence(
    _num(date_variance),
    None if amount_variance is None else _num(amount_variance),
    _num(similarity),
    *(_num(t) for t in tolerances),
  )
  return {"confidence": _score(out.confidence), "matchReasons": out.match_reasons}


def test_match_confidence_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_confidence, parity_fixture("documents/match_confidence.expected.json.gz"))


def _match_score(receipt: dict[str, Any], tx: dict[str, Any], date_variance: Any) -> dict[str, Any]:
  similarity = calculate_merchant_similarity(receipt["merchant"], tx["merchant"])
  variance = amount_variance_for_match(receipt["amount"], receipt["currency"], receipt["sek"], tx["amount"] or 0, tx["currency"], tx["sek"] or 0)
  confidence = calculate_match_confidence(_num(date_variance), variance, similarity)
  return {
    "similarity": _score(similarity),
    "variance": _score(variance),
    "confidence": _score(confidence.confidence),
    "matchReasons": confidence.match_reasons,
  }


def test_match_score_over_the_ts_test_pairs_matches_the_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("documents/match_score.expected.json.gz")
  assert len(fixture.cases) == 39 * 5
  assert_parity(_match_score, fixture)


def test_channel_context_notes_match_the_ts(parity_fixture, assert_parity) -> None:
  def render(ctx: dict[str, Any] | None, options: dict[str, Any] | None = None) -> str | None:
    return render_channel_context_notes(ctx, include_caption=bool((options or {}).get("includeCaption")))

  assert_parity(render, parity_fixture("documents/channel_context_notes.expected.json.gz"))


def test_voucher_ref_from_file_name_matches_the_ts(parity_fixture, assert_parity) -> None:
  def parse(name: str) -> dict[str, object] | None:
    ref = parse_voucher_ref_from_file_name(name)
    return ref.to_dict() if ref else None

  assert_parity(parse, parity_fixture("documents/voucher_ref_from_file_name.expected.json.gz"))


def test_classify_system_prompt_matches_the_ts_byte_for_byte(parity_fixture, assert_parity) -> None:
  def system(company: dict[str, Any]) -> str:
    return build_classify_system(CompanyIdentity(name=company["name"], org_number=company["orgNumber"], former_names=list(company.get("formerNames") or [])))

  assert_parity(system, parity_fixture("documents/classify_system.expected.json.gz"))


def test_classify_prompt_matches_the_ts(parity_fixture, assert_parity) -> None:
  def prompt(args: dict[str, Any]) -> str:
    return build_classify_prompt(file_name=args["fileName"], page_count=args["pageCount"], first_page=args["firstPage"], last_page=args["lastPage"])

  assert_parity(prompt, parity_fixture("documents/classify_prompt.expected.json.gz"))


def test_content_hash_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(content_hash, parity_fixture("documents/content_hash.expected.json.gz"))


def _priced_items(lines: list[dict[str, Any]], default_vat_rate: Any) -> list[dict[str, Any]]:
  """The fields of convert's priced item that the arithmetic decides, built as the conversion builds them."""
  items = []
  for line in lines:
    vat_rate = line.get("vat_rate") if line.get("vat_rate") is not None else default_vat_rate
    line_total, vat_amount = price_line(line.get("amount"), line.get("quantity"), line.get("unit_price"), vat_rate, line.get("vat_amount"))
    amount_given = line.get("amount") is not None
    items.append(
      {
        "quantity": 1 if amount_given else (line["quantity"] if line.get("quantity") is not None else 1),
        "unit_price": line_total if amount_given else (line["unit_price"] if line.get("unit_price") is not None else 0),
        "line_total": line_total,
        "vat_rate": vat_rate,
        "vat_amount": vat_amount,
      }
    )
  return items


def _decimals(values: dict[str, Any]) -> dict[str, Any]:
  """allocate_document_vat answers the TS's doubles (api.vat.document_vat): the harness compares Decimals."""
  return {key: from_double(value) if isinstance(value, float) else value for key, value in values.items()}


def _priced_invoice(
  lines: list[dict[str, Any]], default_vat_rate: Any, fold: bool, vat_breakdown: list[dict[str, Any]] | None, reverse_charge: bool
) -> dict[str, Any]:
  items = _priced_items(lines, default_vat_rate)
  document_vat = document_vat_of_lines(items, [line.get("vat_amount") for line in lines], vat_breakdown)
  if not document_vat.ok:
    return {"code": document_vat.code, "details": _decimals(document_vat.details or {})}
  if fold:
    items, _ = fold_seller_vat(items)
  subtotal, total_vat, total = invoice_totals(items, reverse_charge)
  return {
    "items": items,
    "vat_by_rate": [_decimals(entry) for entry in document_vat.by_rate],
    "subtotal": round_ore(subtotal),
    "vat_amount": round_ore(total_vat),
    "total": total,
  }


def _priced_cases(fixture: Any, *, fold: bool) -> Any:
  return type(fixture)(
    path=fixture.path,
    module=fixture.module,
    export=fixture.export,
    source_rev=fixture.source_rev,
    cases=[c for c in fixture.cases if c.args[2] is fold],
  )


def test_inbox_convert_priced_items_and_totals_match_the_ts(parity_fixture, assert_parity) -> None:
  fixture = _priced_cases(parity_fixture("documents/priced_invoice.expected.json.gz"), fold=False)
  assert len(fixture.cases) > 1000
  assert_parity(_priced_invoice, fixture)


def test_inbox_convert_priced_items_folded_for_a_non_registered_company_match_the_ts(parity_fixture, assert_parity) -> None:
  fixture = _priced_cases(parity_fixture("documents/priced_invoice.expected.json.gz"), fold=True)
  assert len(fixture.cases) > 300
  assert_parity(_priced_invoice, fixture)
