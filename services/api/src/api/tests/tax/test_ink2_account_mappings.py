"""Port of src/lib/reports/ink2/__tests__/ink2-engine.test.ts (53 cases): the BAS-to-INK2R mapping table and the balance
warning."""

import pytest
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tax.ink2.engine import check_balance_warning


def sru_code_for(account_number: str) -> str | None:
  return next((m.sru_code for m in INK2R_ACCOUNT_MAPPINGS if is_account_in_mapping(account_number, m)), None)


# (the TS case, {SRU code: accounts}); None is an account without a post.
POSTS: list[tuple[str, dict[str | None, str]]] = [
  ('1010-1079, 1090-1099 -> 7201 (Immateriella AT excl. förskott)', {'7201': "1010 1050 1079 1090 1099"}),
  ('1088 -> 7202 (Förskott immateriella); 1080-1087 and 1089 stay on 7201', {'7202': "1088", '7201': "1080 1089"}),
  ('1100-1119, 1130-1179, 1190-1199 -> 7214 (Byggnader och mark)', {'7214': "1100 1110 1130 1190"}),
  ('1120-1129 -> 7216 (Förbättringsutgifter annans fastighet)', {'7216': "1120 1129"}),
  ('1180-1189 -> 7217 (Pågående nyanläggningar)', {'7217': "1180 1189"}),
  ('1200-1299 -> 7215 (Maskiner och inventarier)', {'7215': "1200 1250 1299"}),
  ('151x-155x and 158x -> 7251 (Kundfordringar); 1500-1509 has no post', {'7251': "1510 1519 1520 1559 1580", None: "1500"}),
  ('161x, 163x-165x, 168x-169x -> 7261 (Övriga fordringar)', {'7261': "1610 1630 1650 1680 1573 1673"}),
  ('1700-1799 -> 7263 (Förutbetalda kostnader)', {'7263': "1700 1790"}),
  ('1900-1999 -> 7281 (Kassa och bank)', {'7281': "1900 1930 1999"}),
  ('2010-2089 -> 7301 (Bundet EK)', {'7301': "2010 2081 2089"}),
  ('2090-2099 -> 7302 (Fritt EK)', {'7302': "2090 2099"}),
  ('2110-2129 -> 7321 (Periodiseringsfonder)', {'7321': "2110 2120"}),
  ('2150-2159 -> 7322 (Ackumulerade överavskrivningar)', {'7322': "2150 2159"}),
  ('2440-2449 -> 7365 (Leverantörsskulder)', {'7365': "2440 2449"}),
  ('2500-2599 -> 7368 (Skatteskulder)', {'7368': "2500 2510"}),
  ('2600-2799 -> 7369 (Övriga skulder kortfristiga, e.g. moms)', {'7369': "2611 2710"}),
  ('2900-2999 -> 7370 (Upplupna kostnader)', {'7370': "2900 2999"}),
  ('3000-3799 -> 7410 (Nettoomsättning)', {'7410': "3000 3001 3100 3799"}),
  ('3900-3999 -> 7413 (Övriga rörelseintäkter)', {'7413': "3900 3999"}),
  ('4000-4499 -> 7511 (Råvaror)', {'7511': "4000 4010 4499"}),
  ('4600-4699 -> 7512 (Handelsvaror)', {'7512': "4600 4699"}),
  ('5000-6999 ALL -> 7513 (Övriga externa kostnader)', {'7513': "5000 5460 6200 6999"}),
  ('7000-7699 -> 7514 (Personalkostnader)', {'7514': "7000 7210 7699"}),
  ('7800-7899 -> 7515 (Avskrivningar)', {'7515': "7800 7820 7899"}),
  ('7700-7739, 7750-7789 -> 7515 (nedskrivningar AT + återföringar)', {'7515': "7700 7710 7733 7750 7770 7789"}),
  ('7740-7749, 7790-7799 -> 7516 (Nedskrivningar OT)', {'7516': "7740 7749 7790 7799"}),
  ('7900-7999 -> 7517 (Övriga rörelsekostnader)', {'7517': "7900 7999"}),
  ('8300-8399 -> 7417 (Ränteintäkter)', {'7417': "8300 8310"}),
  ('8400-8499 -> 7522 (Räntekostnader)', {'7522': "8400 8499"}),
  ('8900-8989 -> 7528 (Skatt)', {'7528': "8900 8910"}),
  ('8811 -> 7525 (Avsättning till periodiseringsfond)', {'7525': "8811"}),
  ('8819 -> 7420 (Återföring av periodiseringsfond)', {'7420': "8819"}),
  ('8820 -> 7419 (Mottagna koncernbidrag)', {'7419': "8820"}),
  ('8830 -> 7524 (Lämnade koncernbidrag)', {'7524': "8830"}),
  ('8850-8859 -> 7421 (Förändring av överavskrivningar)', {'7421': "8850 8853 8859"}),
  ('8840 + 8860-8899 -> 7422 (Övriga bokslutsdispositioner)', {'7422': "8840 8860 8899"}),
]


class TestInk2rAccountMappings:
  def test_has_mappings_covering_all_ink2r_fields(self) -> None:
    assert len(INK2R_ACCOUNT_MAPPINGS) >= 60

  def test_covers_all_expected_sru_codes(self) -> None:
    codes = {m.sru_code for m in INK2R_ACCOUNT_MAPPINGS}
    assert codes >= {"7201", "7202", "7214", "7215", "7216", "7217", "7281"}
    assert codes >= {"7301", "7302", "7321", "7322", "7365", "7368", "7370"}
    assert codes >= {"7410", "7513", "7514", "7515", "7522", "7528"}

  @pytest.mark.parametrize("posts", [pytest.param(posts, id=name) for name, posts in POSTS])
  def test_the_post_an_account_lands_on(self, posts: dict[str | None, str]) -> None:
    for code, accounts in posts.items():
      assert {account: sru_code_for(account) for account in accounts.split()} == dict.fromkeys(accounts.split(), code)

  def test_boundary_accounts_match_exactly_one_mapping(self) -> None:
    accounts = """
      1087 1088 1088 1089 1099 1100 1119 1120 1129 1130 1199 1200 1299 1311 1589 1610 1559 1560
      1930 1999 2089 2090 2099 2110 2439 2440 2449 2450 2499 2500 2599 2600 2899 2900 3799 3800
      3899 3900 3999 4000 4499 4600 5000 6999 7699 7700 7799 7800 7899 7900 8399 8400
    """.split()
    assert {a: sum(is_account_in_mapping(a, m) for m in INK2R_ACCOUNT_MAPPINGS) for a in accounts} == dict.fromkeys(accounts, 1)

  def test_all_asset_mappings_are_debit_normal(self) -> None:
    balances = [m.normal_balance for m in INK2R_ACCOUNT_MAPPINGS if m.section == "assets"]
    assert balances == ["debit"] * 26

  def test_all_equity_and_liability_mappings_are_credit_normal(self) -> None:
    balances = [m.normal_balance for m in INK2R_ACCOUNT_MAPPINGS if m.section == "equity_liabilities"]
    assert balances == ["credit"] * 24

  def test_income_statement_mappings_have_the_right_normal_balance(self) -> None:
    balances = {m.sru_code: m.normal_balance for m in INK2R_ACCOUNT_MAPPINGS if m.section == "income_statement"}
    assert len(balances) >= 20
    assert (balances["7410"], balances["7513"], balances["7414"]) == ("credit", "debit", "net")


class TestCheckBalanceWarning:
  def test_none_when_perfectly_balanced(self) -> None:
    assert check_balance_warning(100000, 100000) is None

  @pytest.mark.parametrize("difference", [1, 2])
  def test_none_within_the_rounding_tolerance(self, difference: int) -> None:
    assert check_balance_warning(100000, 100000 + difference) is None
    assert check_balance_warning(100000 + difference, 100000) is None

  def test_a_warning_for_3_kr(self) -> None:
    assert check_balance_warning(100000, 100003) is not None
    assert check_balance_warning(100003, 100000) is not None

  def test_none_when_both_totals_are_zero(self) -> None:
    """The TS's "totals are zero" and "no data" cases, the same call."""
    assert check_balance_warning(0, 0) is None

  def test_a_warning_when_assets_are_zero_but_equity_exists(self) -> None:
    assert check_balance_warning(0, 5) is not None

  def test_the_message_carries_the_amounts(self) -> None:
    assert check_balance_warning(100000, 100005) == (
      "Balansräkningen är inte i balans. Tillgångar: 100000 kr, Eget kapital och skulder: 100005 kr (differens: 5 kr)."
    )


class TestMappingTableInvariants:
  def test_exactly_one_mapping_per_sru_code(self) -> None:
    """The engine indexes mappings by code to re-orient reclassified accounts; a duplicate would silently drop one."""
    codes = [m.sru_code for m in INK2R_ACCOUNT_MAPPINGS]
    assert len(codes) == len(set(codes))

  def test_every_sign_reclassification_rule_leaves_the_post_its_range_maps_to(self) -> None:
    """If a range moves to another SRU code, the reclassification would try to relocate accounts that are not in the source
    post."""
    source = {"tax_account_credit_to_liability": "7261", "tax_liability_debit_to_receivable": "7368", "vat_liability_debit_to_receivable": "7369"}
    assert {r.id for r in SIGN_RECLASSIFICATION_RULES} == set(source)
    for rule in SIGN_RECLASSIFICATION_RULES:
      for account in [end for span in rule.ranges for end in span]:
        assert sru_code_for(account) == source[rule.id]
