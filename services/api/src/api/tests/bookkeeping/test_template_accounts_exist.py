"""Port of src/lib/bookkeeping/__tests__/template-accounts-exist.test.ts (6 cases): BOOKING_TEMPLATES reference only
real BAS accounts.

Every account a booking template names must exist in BAS 2026: account-backfill seeds a missing account into a
company's chart on demand ONLY if it appears in the BAS reference, so a template naming any other account fails with
AccountsNotInChartError every time it is used, for every company. telecom_mobile's move to 6212 is booking-templates.ts at f55bc8614
(bookkeeping.delta.18), so its case is behind the pin until that chunk lands.
"""

from api.accounts import service as accounts
from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_ACCOUNTS
from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, get_template_by_id
from api.bookkeeping.form_accounts import get_form_seeded_account
from api.closing.service import DEFAULT_ACCOUNTS_BY_CATEGORY
from api.common.zod import compile_js_regex
from api.tests.port_manifest import behind_pin

ACCOUNT_FIELDS = ("debit_account", "credit_account", "debit_account_ab", "credit_account_ab")
_FREE_ACCOUNT = compile_js_regex(r"[Ff]ritt konto")


class TestBookingTemplatesReferenceOnlyRealBasAccounts:
  def test_every_referenced_account_resolves_in_bas_2026(self) -> None:
    missing: list[str] = []
    for t in BOOKING_TEMPLATES:
      for field in ACCOUNT_FIELDS:
        account = t.get(field)
        if not account:
          continue
        # Form-seeded accounts (3901 Medlemsavgifter) are seeded by seed_chart_of_accounts() for the form whose
        # templates use them.
        if not accounts.get_bas_reference(account) and not get_form_seeded_account(account):
          missing.append(f"{t['id']}.{field} = {account}")
    assert missing == [], (
      "These templates name accounts that do not exist in BAS 2026, so account-backfill cannot seed them and every booking through them fails:\n  "
      + "\n  ".join(missing)
    )

  def test_account_numbers_are_strings_never_numbers(self) -> None:
    for t in BOOKING_TEMPLATES:
      for field in ACCOUNT_FIELDS:
        if field not in t:
          continue
        assert isinstance(t.get(field), str), f"{t['id']}.{field}"

  def test_a_vat_bearing_purchase_never_debits_equity_or_revenue(self) -> None:
    # Catches a transposed account number that happens to exist. Class 1 is legitimate (equipment_capital debits 1220
    # Inventarier and reclaims VAT) and classes 4-7 are ordinary costs; a purchase can never debit class 2 (equity and
    # liabilities) or class 3 (revenue): those would be a sign error, not a categorisation choice.
    forbidden = {2, 3}
    for t in BOOKING_TEMPLATES:
      if not t["vat_rate"] or t["direction"] != "expense":
        continue
      cls = int(t["debit_account"][0])
      assert cls not in forbidden, (
        f"{t['id']} charges VAT {t['vat_rate']} but debits {t['debit_account']} (class {cls}): a purchase cannot debit equity/liabilities or revenue"
      )

  # Regression guard for #2632: the BAS 2026 catalogue update turned 1230/1240/1249/1250/1259/1260/1269 into "(Fritt
  # konto ...)" entries, accounts that exist but carry no prescribed meaning. A booking on a free account is
  # unreadable to the SIE reader, the INK2R mapping and the next accountant.
  def test_never_targets_a_free_bas_account(self) -> None:
    free: list[str] = []
    for t in BOOKING_TEMPLATES:
      for field in ACCOUNT_FIELDS:
        account = t.get(field)
        if not account:
          continue
        reference = accounts.get_bas_reference(account)
        if _FREE_ACCOUNT.search((reference or {}).get("account_name") or ""):
          free.append(f"{t['id']}.{field} = {account}")
    assert free == [], 'These templates book onto BAS 2026 free accounts ("(Fritt konto ...)"), which have no prescribed meaning:\n  ' + "\n  ".join(free)

  # BAS 2026 splits telephony: 6211 Fast telefoni, 6212 Mobiltelefon. The mobile subscription template debited 6211, so
  # every mobile plan it proposed or booked landed on the landline account, while the Inkorg's purchase category for a
  # mobile plan named 6212. The two must agree.
  @behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "telecom_mobile debits 6212 Mobiltelefon")
  def test_telecom_mobile_debits_the_bas_mobile_account_the_mobile_purchase_category_names(self) -> None:
    template = get_template_by_id("telecom_mobile")
    assert template is not None
    assert template["debit_account"] == SE_PURCHASE_CATEGORY_ACCOUNTS["expense.telecom.mobile"][0]
    reference = accounts.get_bas_reference(template["debit_account"])
    assert (reference or {}).get("account_name") == "Mobiltelefon"

  # The capitalizing template and the fixed-asset module must agree on where an inventarie lives, or the autobooked
  # purchase and the asset register it later feeds sit on different accounts.
  def test_equipment_capital_capitalizes_to_the_asset_module_default_for_equipment(self) -> None:
    template = get_template_by_id("equipment_capital")
    assert template is not None
    assert template["debit_account"] == DEFAULT_ACCOUNTS_BY_CATEGORY["equipment"]["asset"]
    reference = accounts.get_bas_reference(template["debit_account"])
    assert (reference or {}).get("account_name") == "Inventarier, verktyg och installationer"
