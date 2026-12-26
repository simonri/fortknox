"""accounted#180: a 0 kr bolagsskatt preview names the proposals that zero it, the tax without them and whether skipping one is a way
to pay tax this year (src/lib/bokslut/__tests__/zeroed-tax.test.ts, the 4 cases of explainZeroedTax; the 2 of the message catalogues
are in apps/web/src/lib/bokslut/zeroed-tax.test.ts)."""

from typing import Any

from api.closing.zeroed_tax import explain_zeroed_tax

type Row = dict[str, Any]

OVERAVSKRIVNING: Row = {"kind": "overavskrivningar", "label": "Förändring av överavskrivningar", "resultEffect": -60_000}
AVSATTNING: Row = {"kind": "periodiseringsfond_avsattning", "label": "Avsättning till periodiseringsfond", "resultEffect": -2}
SLP: Row = {"kind": "sarskild_loneskatt", "label": "Särskild löneskatt", "resultEffect": -500}
ATERFORING: Row = {"kind": "periodiseringsfond_ateforing", "label": "Återföring periodiseringsfond 2020", "resultEffect": 1_000}


def basis(*pending: Row, **overrides: Any) -> Row:
  zeroed_by = [proposal for proposal in pending if proposal["resultEffect"] < 0]
  figures = {"bookedResultBeforeTax": 50_000, "taxWithProposals": 0, "taxAsBooked": 10_300}
  return {**figures, "pending": list(pending), "zeroedBy": zeroed_by, **overrides}


def test_names_the_optional_proposals_the_tax_without_them_and_offers_the_skip() -> None:
  assert explain_zeroed_tax(basis(OVERAVSKRIVNING, AVSATTNING)) == ([OVERAVSKRIVNING, AVSATTNING], 10_300, True)


def test_gives_no_figure_when_a_mandatory_aterforing_is_pending_but_still_offers_the_skip() -> None:
  assert explain_zeroed_tax(basis(ATERFORING, OVERAVSKRIVNING)) == ([OVERAVSKRIVNING], None, True)


def test_offers_no_skip_when_only_a_tax_owed_zeroes_it() -> None:
  assert explain_zeroed_tax(basis(SLP)) == ([SLP], None, False)


def test_is_none_when_no_proposal_zeroes_the_tax() -> None:
  assert explain_zeroed_tax(None) is None
  assert explain_zeroed_tax(basis(OVERAVSKRIVNING, taxWithProposals=1_000, zeroedBy=[])) is None
