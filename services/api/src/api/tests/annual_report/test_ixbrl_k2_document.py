"""The K2 iXBRL document (src/lib/bokslut/ixbrl/__tests__/k2-document.test.ts)."""

import re
from typing import Any

import pytest
from api.annual_report.ixbrl.document.layout import embed_kontrollsumma
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.tests.annual_report.ixbrl_inputs import amount, assert_well_formed, facts_of, generate, make_input
from api.tests.annual_report.trial_balance_years import CURRENT


def _xhtml(ixbrl: dict[str, Any]) -> str:
  return generate(ixbrl)["xhtml"]


@pytest.fixture(scope="module")
def xhtml() -> str:
  return _xhtml(make_input())


class TestTheDocument:
  def test_is_well_formed(self, xhtml: str) -> None:
    assert_well_formed(xhtml)

  def test_declares_the_container(self, xhtml: str) -> None:
    """TA §3/§4: UTF-8, title, programvara meta, no scripts."""
    assert xhtml.startswith('<?xml version="1.0" encoding="utf-8"?>')
    assert "<title>" in xhtml
    assert '<meta name="programvara" content="Arcim Technology AB - Fortknox"/>' in xhtml
    assert '<meta name="programversion" content="1.0"/>' in xhtml
    assert 'xmlns="http://www.w3.org/1999/xhtml"' in xhtml
    assert "<script" not in xhtml
    assert "&nbsp;" not in xhtml

  def test_references_the_entry_point_and_the_faststallelseintyg_schema(self, xhtml: str) -> None:
    assert "http://xbrl.taxonomier.se/se/fr/gaap/k2-all/ab/risbs/2024-09-12/se-k2-ab-risbs-2024-09-12.xsd" in xhtml
    assert "http://xbrl.taxonomier.se/se/fr/gaap/coa/rplc/2020-12-01/se-coa-rplc-2020-12-01.xsd" in xhtml

  def test_declares_the_contexts_with_bolagsverkets_scheme(self, xhtml: str) -> None:
    """TA §2.16."""
    for context in ("period0", "period1", "period2", "balans0", "balans1", "balans2"):
      assert f'<xbrli:context id="{context}">' in xhtml
    assert 'scheme="http://www.bolagsverket.se"' in xhtml
    assert "<xbrli:startDate>2025-01-01</xbrli:startDate>" in xhtml
    assert "<xbrli:instant>2025-12-31</xbrli:instant>" in xhtml
    assert "<xbrli:measure>iso4217:SEK</xbrli:measure>" in xhtml

  def test_hides_the_vallistor_and_the_days_of_the_year(self, xhtml: str) -> None:
    """TA §2.15/§3.9.3."""
    assert "<ix:hidden>" in xhtml
    for name in (
      "se-mem-base:SprakSvenskaMember",
      "se-mem-base:LandSverigeMember",
      "se-mem-base:ValutaSvenskaKronorMember",
      "se-mem-base:FinansiellRapportStyrelsenVerkstallandeDirektorenAvgerArsredovisningMember",
      "se-cd-base:RakenskapsarForstaDag",
      "se-cd-base:RakenskapsarSistaDag",
    ):
      assert name in xhtml

  def test_wraps_the_faststallelseintyg_for_the_kontrollsumma(self, xhtml: str) -> None:
    """TA §4.4-4.5."""
    assert 'id="id-innehall-faststallelseintyg"' in xhtml
    assert "se-bol-base:ArsstammaIntygande" in xhtml
    assert "se-bol-base:IntygandeOriginalInnehall" in xhtml
    assert '<ix:continuation id="intygande_forts">' in xhtml
    assert ">2026-03-15</ix:nonNumeric>" in xhtml
    assert 'ID_DATUM_UNDERTECKNANDE_FASTSTALLELSEINTYG">2026-02-25<' in xhtml

  def test_tags_the_statements_with_a_presentational_minus(self, xhtml: str) -> None:
    assert (
      '<ix:nonFraction contextRef="period0" name="se-gen-base:Nettoomsattning" unitRef="SEK" decimals="0" scale="0" format="ixt:numspacecomma">'
      + "1 000 000</ix:nonFraction>"
      in xhtml
    )
    # A cost: the minus outside the element, a positive fact value.
    [personnel] = facts_of(xhtml, "Personalkostnader", "period0")
    assert (personnel.shown, personnel.minus_shown, personnel.value) == ("525 660", True, 525_660)
    # A deviating sign: avsättning till periodiseringsfond (credit concept, debit value).
    assert all(fact.value < 0 for fact in facts_of(xhtml, "ForandringPeriodiseringsfond", "period0"))
    assert re.search(r'name="se-gen-base:ForandringPeriodiseringsfond"[^>]*sign="-"', xhtml)
    # The totals in both years (kontrollera 3001/3002).
    assert [fact.value for fact in facts_of(xhtml, "Tillgangar", "balans0")] == [380_000]
    assert [fact.value for fact in facts_of(xhtml, "EgetKapitalSkulder", "balans0")] == [380_000]
    assert [fact.value for fact in facts_of(xhtml, "Tillgangar", "balans1")] == [253_000]

  def test_tags_7833_depreciation_and_a_debit_2650(self) -> None:
    def row(account: str, debit: int, credit: int) -> dict[str, Any]:
      return {"account_number": account, "account_name": account, "closing_debit": debit, "closing_credit": credit}

    booked = [row("1250", 50, 0), row("1259", 0, 10), row("1930", 75, 0), row("2081", 0, 50), row("2650", 25, 0)]
    pair = TrialBalancePair(full=[*booked, row("2099", 0, 90)], pre_closing=[*booked, row("3010", 0, 100), row("7833", 10, 0)])
    mapping = map_trial_balances_to_k2(pair, None)
    xhtml = _xhtml(make_input() | {"rr": mapping.rr, "br": mapping.br, "totals": mapping.totals})
    [depreciation] = facts_of(xhtml, "AvskrivningarNedskrivningarMateriellaImmateriellaAnlaggningstillgangar", "period0")
    [receivable] = facts_of(xhtml, "OvrigaFordringarKortfristiga", "balans0")
    assert (depreciation.shown, receivable.shown) == ("10", "25")

  def test_tags_each_signer_with_a_date_of_their_own(self, xhtml: str) -> None:
    """TA §2.9.1."""
    assert "se-gaap-ext:UnderskriftArsredovisningForetradareTuple" in xhtml
    assert xhtml.count('name="se-gen-base:UnderskriftHandlingTilltalsnamn"') == 2
    assert len(re.findall(r'name="se-gen-base:UndertecknandeDatum"[^>]*tupleRef="', xhtml)) == 2
    assert ">2026-02-21</ix:nonNumeric>" in xhtml
    # Datering av årsredovisning is tagged: the year starts after 2024-07-01.
    assert "se-gen-base:UndertecknandeArsredovisningDatum" in xhtml

  def test_tags_soliditet_as_procent(self, xhtml: str) -> None:
    """TA §2.12."""
    assert (
      '<ix:nonFraction contextRef="balans0" name="se-gen-base:Soliditet" unitRef="procent" decimals="3" scale="-2" format="ixt:numspacecomma">'
      + "64,5</ix:nonFraction>"
      in xhtml
    )
    assert facts_of(xhtml, "Nettoomsattning", "period2")

  def test_tags_medelantal_with_the_taxonomys_unit(self, xhtml: str) -> None:
    """TA §2.14."""
    assert '<ix:nonFraction contextRef="period0" name="se-gen-base:MedelantaletAnstallda" unitRef="antal-anstallda"' in xhtml
    assert "<xbrli:measure>se-k2-type:AntalAnstallda</xbrli:measure>" in xhtml

  def test_tags_the_disclosure_notes(self, xhtml: str) -> None:
    assert [fact.shown for fact in facts_of(xhtml, "LangfristigaSkulderForfallerSenare5Ar", "balans0")] == ["0"]
    for concept in ("NotStalldaSakerheter", "NotEventualforpliktelser", "NotUpplysningModerforetag"):
      assert f'name="se-gen-base:{concept}"' in xhtml

  def test_tags_the_resultatdisposition_as_the_balance_sheet(self, xhtml: str) -> None:
    for concept in ("ForslagDispositionBalanserasINyRakning", "ForslagDisposition", "FrittEgetKapital"):
      assert {fact.shown for fact in facts_of(xhtml, concept, "balans0")} == {"220 000"}

  def test_does_not_tag_a_dividend_when_none_is_proposed(self, xhtml: str) -> None:
    assert "ForslagDispositionUtdelning" not in xhtml

  def test_warns_of_nothing(self) -> None:
    assert generate(make_input())["warnings"] == []

  def test_the_kontrollsumma_goes_into_the_head(self, xhtml: str) -> None:
    """TA §4.5.2."""
    checked = embed_kontrollsumma(xhtml, "abc123==", "SHA-256")
    assert '<meta name="ixbrl.innehall.kontrollsumman" content="abc123=="/>' in checked
    assert '<meta name="ixbrl.innehall.kontrollsumman.algoritm" content="SHA-256"/>' in checked
    assert_well_formed(checked)

  def test_stays_under_5_mb(self, xhtml: str) -> None:
    """TA §4.2.1."""
    assert len(xhtml.encode()) < 5 * 1024 * 1024


class TestVariants:
  def test_tags_a_proposed_dividend(self) -> None:
    """TA §2.9.2."""
    ixbrl = make_input()
    ixbrl["forvaltningsberattelse"]["resultatdisposition"] |= {"utdelning": 50_000, "balanseras_i_ny_rakning": 170_000}
    assert [fact.shown for fact in facts_of(_xhtml(ixbrl), "ForslagDispositionUtdelning", "balans0")] == ["50 000"]

  def test_tags_fri_overkursfond_as_its_own_concept(self) -> None:
    """TA §2.7.3: identical to the balance sheet's."""
    ixbrl = make_input()
    ixbrl["br"]["Overkursfond"] = amount(50_000, 50_000)
    ixbrl["forvaltningsberattelse"]["resultatdisposition"] |= {"overkursfond": 50_000, "summa": 270_000, "balanseras_i_ny_rakning": 270_000}
    xhtml = _xhtml(ixbrl)
    assert [fact.shown for fact in facts_of(xhtml, "Overkursfond", "balans0")] == ["50 000"] * 2
    # BalanseratResultat stays strictly balanserat (not balanserat + 2097).
    assert {fact.shown for fact in facts_of(xhtml, "BalanseratResultat", "balans0")} == {"100 000"}

  def test_a_deviating_cost_prints_without_the_minus(self) -> None:
    """Net income on a cost line: sign="-" carries the deviation."""
    ixbrl = make_input()
    ixbrl["rr"]["OvrigaExternaKostnader"] = amount(-5_000)
    [fact] = facts_of(_xhtml(ixbrl), "OvrigaExternaKostnader", "period0")
    assert (fact.value, fact.minus_shown) == (-5_000, False)

  def test_leaves_out_the_date_of_an_unsigned_request(self) -> None:
    ixbrl = make_input()
    ixbrl["underskrifter"]["signers"][1]["signed_date"] = None
    xhtml = _xhtml(ixbrl)
    assert xhtml.count('name="se-gen-base:UndertecknandeDatum"') == 1
    assert xhtml.count('name="se-gen-base:UnderskriftHandlingTilltalsnamn"') == 2
    assert_well_formed(xhtml)

  def test_a_missing_agm_date_is_a_placeholder(self) -> None:
    ixbrl = make_input()
    ixbrl["faststallelseintyg"]["arsstamma_datum"] = None
    xhtml = _xhtml(ixbrl)
    assert 'name="se-bol-base:Arsstamma"' not in xhtml
    assert "[datum för årsstämma saknas]" in xhtml
    assert_well_formed(xhtml)

  def test_a_first_year_has_no_comparison_columns(self) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, None)
    ixbrl = make_input() | {"previous_period": None, "is_first_fiscal_year": True}
    ixbrl |= {"rr": mapping.rr, "br": mapping.br, "totals": mapping.totals}
    fb = ixbrl["forvaltningsberattelse"]
    fb["flerarsoversikt"], fb["flerars_perioder"] = fb["flerarsoversikt"][:1], fb["flerars_perioder"][:1]
    fb["eget_kapital"]["balanseras_i_ny_rakning"] = 0
    xhtml = _xhtml(ixbrl)
    assert '<xbrli:context id="period1">' not in xhtml
    assert '<xbrli:context id="balans1">' not in xhtml
    assert_well_formed(xhtml)

  def test_an_unknown_post_is_not_rendered(self) -> None:
    ixbrl = make_input()
    ixbrl["rr"]["PahittatBegrepp"] = amount(1)
    assert "PahittatBegrepp" not in _xhtml(ixbrl)

  def test_a_locked_versions_json_makes_the_same_document(self, xhtml: str) -> None:
    """A version stores the statements as plain JSON objects with numbers."""

    def stored(amounts: dict[str, Any]) -> dict[str, Any]:
      return {name: {"current": float(each.current), "previous": float(each.previous)} for name, each in amounts.items()}

    ixbrl = make_input()
    totals = {name: getattr(ixbrl["totals"], name) for name in ixbrl["totals"].__dataclass_fields__}
    assert _xhtml(ixbrl | {"rr": stored(ixbrl["rr"]), "br": stored(ixbrl["br"]), "totals": stored(totals)}) == xhtml
