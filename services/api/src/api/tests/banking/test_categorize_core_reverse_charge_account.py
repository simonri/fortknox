"""Port of src/lib/transactions/__tests__/categorize-core.reverse-charge-account.test.ts (22).

A reverse charge booked on a bank row lands its base in one momsdeklaration box. The cost account the booking ends on
(the category's, or an account_override) may report a box itself: then the 45xx/4598 basis pair beside it would declare
the purchase a second time, or the account's box would be another than the one stated. The utlägg path refuses those
accounts; so must every categorize door.

The row, the settings, the chart with its momskoder and the learned templates are database rows, so the company's chart
is read by the booking itself where the TS passed `loadChart`. The approval cases run categorize_matched_transaction;
the API and agent doors run categorize_transaction, asserted in the shape the TS gives its outcomes. The refusals and
the box rule (reverseChargeAccountRefusal, templateBoxRefusal, over bookkeeping's rc-basis-reconcile.ts and
voucher-line-vat-code.ts) land with the rest of categorize-core.ts, so their cases are strict behind_pin on it.
"""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, set_settings, tx
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.categorize_core import categorize_matched_transaction, categorize_transaction

pytestmark = pytest.mark.asyncio
__all__ = ["core"]

CODE = "TX_CATEGORIZE_REVERSE_CHARGE_ACCOUNT"

account_refusal = behind_categorize_core("reverseChargeAccountConflict refuses the cost account")
service = behind_categorize_core("categorizeTransaction, the service behind the API and agent doors")
template_box = behind_categorize_core("templateBoxRefusal holds a named box against the template's own")


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  await insert_period(core.session, core.company, core.user.id)
  return core


async def chart(c: Core, *accounts: str, **momskoder: tuple[str, float]) -> None:
  """Active chart rows: plain accounts, and `k5420=(default_vat_treatment, default_vat_rate)`."""
  for account in accounts:
    await insert_account(c.session, c.company, c.user.id, account)
  for key, (treatment, rate) in momskoder.items():
    await insert_account(c.session, c.company, c.user.id, key.removeprefix("k"), default_vat_treatment=treatment, default_vat_rate=rate)


async def bank_row(c: Core, amount: int = -1000) -> str:
  return await tx(c.session, c.company, c.user, amount=amount, amount_sek=amount, exchange_rate=1, tx_date=date(2026, 7, 10), description="FOREIGN SAAS")


async def approve(c: Core, account_override: str | None, kind: str | None, box_param: str | None = None) -> tuple[dict[str, Any], list[str] | None]:
  """Book a row as a reverse-charge software purchase at the approval door (the MCP commit, the bulk drivers),
  optionally on another account: the result, and the posted cost account and VAT lines (None when refused)."""
  c.created.clear()
  opts: Any = {"category": "expense_software", "vatTreatment": "reverse_charge"}
  if kind:
    opts["reverseChargeKind"] = kind
  if account_override:
    opts["accountOverride"] = account_override
  if box_param:
    opts["reverseChargeBoxParam"] = box_param
  result = await categorize_matched_transaction(c.session, c.user.id, c.company, await bank_row(c), opts)
  if not c.created:
    return dict(result), None
  mapping = c.created[0]["mapping"]
  return dict(result), [mapping["debit_account"], *(line["account_number"] for line in mapping["vat_lines"])]


async def refused_at_approval(c: Core, account_override: str | None, kind: str, box_param: str | None = None) -> str:
  result, posted = await approve(c, account_override, kind, box_param)
  assert posted is None, account_override
  assert (result["status"], result["errorCode"]) == (400, CODE), account_override
  return str(result["error"])


async def via_api(c: Core, account_override: str, kind: str) -> dict[str, Any]:
  """The same at an API or agent door, where the caller names the box (reverse_charge_box_param): a dry run."""
  return await categorize_transaction(
    c.session,
    c.user.id,
    c.company,
    await bank_row(c),
    {
      "is_business": True,
      "category": "expense_software",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": kind,
      "account_override": account_override,
    },
    dry_run=True,
    on_booked="refuse",
    invoice_match_intercept=False,
    reverse_charge_box_param="reverse_charge_kind",
  )


def assert_refused(outcome: dict[str, Any], code: str, **details: Any) -> dict[str, str]:
  """The refusal's code and (at least) these details; answers its message."""
  assert (outcome["ok"], outcome["code"]) == (False, code)
  assert {k: outcome["details"].get(k) for k in details} == details
  return dict(outcome.get("message") or {})


class TestCategorizeReverseChargeOnACostAccountThatReportsABoxItself:
  @account_refusal
  async def test_refuses_an_override_onto_the_import_basis_instead_of_booking_a_ruta_22_basis_beside_it(self, world: Core) -> None:
    await chart(world, "4545")
    error = await refused_at_approval(world, "4545", "non_eu_services")
    # The reverse charge is what is wrong on an import base, not the account.
    assert "Konto 4545 är beskattningsunderlaget vid import (ruta 50)" in error
    assert "Bokför importen utan omvänd betalningsskyldighet, med importmomsen" in error

  @account_refusal
  async def test_refuses_trepartshandel_and_the_4598_offset_as_the_cost_account(self, world: Core) -> None:
    await chart(world, "4512", "4598")
    triangulation = await refused_at_approval(world, "4512", "eu_services")
    assert "ruta 37" in triangulation
    assert "ingen omvänd betalningsskyldighet: bokför det utan den" in triangulation.split("ruta 37", 1)[1]
    assert "Konto 4598 är motkontot till underlaget" in await refused_at_approval(world, "4598", "eu_services")

  @account_refusal
  async def test_refuses_a_momskod_of_import_or_trepartshandel_or_reverse_charge_without_a_swedish_rate(self, world: Core) -> None:
    await chart(world, k6550=("import_goods", 0.25), k6551=("triangulation_eu_goods", 0), k6552=("reverse_charge_eu_services", 0))
    errors = {account: await refused_at_approval(world, account, "eu_services") for account in ("6550", "6551", "6552")}
    # Only the momskod without a sats is answered with the kontoplan.
    assert [account for account, error in errors.items() if "Rätta kontots momssats i kontoplanen" in error] == ["6552"]

  @account_refusal
  async def test_refuses_the_categorys_own_account_too_when_its_momskod_declares_another_box(self, world: Core) -> None:
    await chart(world, k5420=("import_goods", 0.25))
    await refused_at_approval(world, None, "eu_services")

  @service
  async def test_refuses_where_the_caller_names_the_box_an_account_that_reports_its_own_ruta_for_another_purchase(self, world: Core) -> None:
    await chart(world, "4531", k6541=("reverse_charge_eu_services", 0.25))
    # 4531 is ruta 22: a named EU service (ruta 21) cannot land there.
    named = await via_api(world, "4531", "eu_services")
    assert_refused(named, CODE, reason="other_kind", account_number="4531", account_box="ruta22", requested_box="ruta21", parameter="reverse_charge_kind")
    # A momskod makes the account report its box as 4531 does by number.
    assert_refused(await via_api(world, "6541", "non_eu_services"), CODE, reason="other_kind", account_box="ruta21")
    # The box it reports itself is accepted.
    assert (await via_api(world, "4531", "non_eu_services"))["ok"] is True

  @account_refusal
  async def test_holds_a_box_named_at_staging_against_the_account_at_approval(self, world: Core) -> None:
    # Staged on 6541 as a service from outside the EU (ruta 22, booked by the pair); the company then set 6541 to
    # report ruta 21 itself.
    await chart(world, k6541=("reverse_charge_eu_services", 0.25))
    error = await refused_at_approval(world, "6541", "non_eu_services", "vat_treatment")
    assert "Konto 6541 redovisar själv ruta 21, men vat_treatment anger ruta 22" in error

  async def test_does_not_hold_a_box_read_off_the_underlag_against_the_account_at_approval(self, world: Core) -> None:
    """The second half of the TS's "holds a box named at staging" case."""
    await chart(world, k6541=("reverse_charge_eu_services", 0.25))
    # The box the underlag gave is no statement: the account's own box decides, as at staging.
    assert (await approve(world, "6541", "non_eu_services"))[1] == ["6541", "2645", "2614"]

  @service
  async def test_tells_a_caller_only_no_box_on_an_account_that_reports_ruta_23_or_24_which_no_door_can_name(self, world: Core) -> None:
    await chart(world, "4415", "4425", "4531")
    for account, box in (("4415", "ruta23"), ("4425", "ruta24")):
      message = assert_refused(
        await via_api(world, account, "eu_services"), CODE, reason="other_kind", account_number=account, account_box=box, requested_box="ruta21"
      )
      assert "Stämmer kontot, ange ingen ruta, så gäller kontots egen" in message["sv"], account
      assert "ange ruta 23" not in message["sv"] and "ange ruta 24" not in message["sv"], account
      assert "If the account is right, name no box, and the account's own applies" in message["en"], account
    # A box a caller can name (4531, ruta 22) is still offered.
    named = assert_refused(await via_api(world, "4531", "eu_services"), CODE)
    assert "Stämmer kontot, ange ruta 22 eller ingen ruta" in named["sv"]

  @service
  async def test_refuses_a_catalog_template_whose_cost_account_the_company_set_to_the_import_basis(self, world: Core) -> None:
    # it_saas_eu books reverse charge on 5420, which this company reports in ruta 50.
    await chart(world, k5420=("import_goods", 0.25))
    outcome = await categorize_transaction(
      world.session,
      world.user.id,
      world.company,
      await bank_row(world),
      {"is_business": True, "template_id": "it_saas_eu"},
      dry_run=True,
      on_booked="refuse",
      invoice_match_intercept=False,
    )
    assert_refused(outcome, CODE, reason="other_box", account_number="5420", account_box="ruta50")

  @service
  async def test_refuses_a_learned_template_on_the_import_basis_on_a_purchase_and_on_its_refund(self, world: Core) -> None:
    async def learned(amount: int, account: str) -> dict[str, Any]:
      """A learned pair on `account` with reverse charge, booked on a row of `amount`."""
      template = await insert_template(
        world.session,
        world.company,
        counterparty_name=f"Freight forwarder {account} {amount}",
        counterparty_aliases=[],
        debit_account=account,
        credit_account="1930",
        vat_treatment="reverse_charge",
        vat_account="2645",
        category="expense_other",
      )
      return await categorize_transaction(
        world.session,
        world.user.id,
        world.company,
        await bank_row(world, amount),
        {"is_business": True, "counterparty_template_id": template["id"]},
        dry_run=True,
        on_booked="refuse",
        invoice_match_intercept=False,
      )

    assert_refused(await learned(-1000, "4545"), CODE, reason="other_box", account_number="4545")
    # Money back against the learned direction mirrors the set: the basis and the cost line sit on the credit side,
    # and the rule reads them there.
    assert_refused(await learned(1000, "4545"), CODE, reason="other_box", account_number="4545")
    # On an ordinary cost account the refund books the mirrored set: the rule read the credit side, not an empty one.
    refund = await learned(1000, "6540")
    assert refund["ok"] is True
    mapping = refund["preview"]["mappingResult"]
    assert mapping["credit_account"] == "6540"
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in mapping["vat_lines"]] == [
      ("2645", 0, 250),
      ("2614", 250, 0),
      ("4535", 0, 1000),
      ("4598", 1000, 0),
    ]

  async def test_still_books_an_ordinary_cost_account_with_the_pair_and_an_own_box_account_without_it(self, world: Core) -> None:
    await chart(world, "6540", "4531", "7610")
    assert (await approve(world, "6540", "eu_services"))[1] == ["6540", "2645", "2614", "4535", "4598"]
    assert (await approve(world, "4531", "non_eu_services"))[1] == ["4531", "2645", "2614"]
    # No box named: the account's own box decides.
    assert (await approve(world, "4531", None))[1] == ["4531", "2645", "2614"]
    # A class 7 account reports no box: the pair books it, as for an utlägg.
    assert (await approve(world, "7610", "eu_services"))[1] == ["7610", "2645", "2614", "4535", "4598"]


def pattern(cost_accounts: list[str], basis: str) -> dict[str, Any]:
  """A learned line pattern: a cost line on each account, then its own basis pair."""
  return {
    "vat_treatment": None,
    "vat_account": None,
    "line_pattern": [
      *({"account": account, "type": "business", "side": "debit", "ratio": 1 / len(cost_accounts)} for account in cost_accounts),
      {"account": basis, "type": "business", "side": "debit", "ratio": 1},
      {"account": "4598", "type": "business", "side": "credit", "ratio": 1},
    ],
  }


async def learned_template(c: Core, **fields: Any) -> dict[str, str]:
  """A learned single pair with reverse charge on an ordinary cost account, with `fields` over it."""
  values: dict[str, Any] = {
    "counterparty_name": "Foreign consultant",
    "counterparty_aliases": [],
    "debit_account": "6540",
    "credit_account": "1930",
    "vat_treatment": "reverse_charge",
    "vat_account": "2645",
    "category": "expense_other",
    **fields,
  }
  return {"counterparty_template_id": str((await insert_template(c.session, c.company, **values))["id"])}


async def via_template(c: Core, by: dict[str, str], kind: str | None, *, dry_run: bool = True, amount: int = -1000) -> dict[str, Any]:
  """A dry run at the v1 door: the template, reverse charge, and the box named. Money in books a learned purchase as
  its refund."""
  c.created.clear()
  return await categorize_transaction(
    c.session,
    c.user.id,
    c.company,
    await bank_row(c, amount),
    {"is_business": True, **by, "vat_treatment": "reverse_charge", **({"reverse_charge_kind": kind} if kind else {})},
    dry_run=dry_run,
    on_booked="refuse",
    invoice_match_intercept=False,
    reverse_charge_box_param="reverse_charge_kind",
  )


def booked(outcome: dict[str, Any]) -> tuple[str, list[str], str | None]:
  """The previewed booking: its cost account, its VAT lines and the box echoed."""
  assert outcome["ok"] is True and outcome["dryRun"] is True, outcome
  preview = outcome["preview"]
  mapping = preview["mappingResult"]
  return mapping["debit_account"], [line["account_number"] for line in mapping["vat_lines"]], preview.get("reverse_charge_kind")


@template_box
class TestCategorizeABoxNamedBesideATemplate:
  """A template books its own reverse-charge box: the basis pair it was built with, or the box its cost account reports
  itself. A caller that names another box beside it (reverse_charge_kind at the v1 doors) would get the template's box
  declared while the preview echoes the named one."""

  async def test_refuses_a_box_the_catalog_template_does_not_book_whether_its_account_or_its_pair_declares_the_box(self, world: Core) -> None:
    # goods_purchase_eu books on 4515, which reports ruta 20 itself.
    assert_refused(
      await via_template(world, {"template_id": "goods_purchase_eu"}, "non_eu_services"),
      "VALIDATION_ERROR",
      field="reverse_charge_kind",
      template_id="goods_purchase_eu",
      template_boxes=["ruta20"],
      requested_box="ruta22",
    )
    # it_saas_non_eu books its basis pair in ruta 22, it_saas_eu in ruta 21.
    non_eu = await via_template(world, {"template_id": "it_saas_non_eu"}, "eu_services")
    assert_refused(non_eu, "VALIDATION_ERROR", template_boxes=["ruta22"], requested_box="ruta21")
    eu = await via_template(world, {"template_id": "it_saas_eu"}, "non_eu_services")
    assert_refused(eu, "VALIDATION_ERROR", template_boxes=["ruta21"], requested_box="ruta22")

  async def test_says_which_box_the_template_books_and_what_to_send_instead(self, world: Core) -> None:
    message = assert_refused(await via_template(world, {"template_id": "goods_purchase_eu"}, "non_eu_services"), "VALIDATION_ERROR")
    assert message == {
      "sv": "Mallen bokför köpet i ruta 20, men reverse_charge_kind anger ruta 22. Stämmer mallen, ange ruta 20 eller ingen ruta. "
      + "Annars bokför transaktionen med en kategori och den angivna rutan.",
      "en": "The template books the purchase in box 20, but reverse_charge_kind names box 22. If the template is right, name box 20 or no box. "
      + "Otherwise book the transaction by category with the box named.",
    }

  async def test_refuses_a_box_a_learned_template_does_not_book_and_the_booking_posts_nothing(self, world: Core) -> None:
    learned = await learned_template(world)
    dry = await via_template(world, learned, "non_eu_services")
    assert_refused(dry, "VALIDATION_ERROR", field="reverse_charge_kind", **learned, template_boxes=["ruta21"], requested_box="ruta22")
    assert_refused(await via_template(world, learned, "non_eu_services", dry_run=False), "VALIDATION_ERROR")
    assert world.created == []
    # A learned line pattern replays its own basis pair: ruta 22 on 4531.
    on_ruta_22 = await learned_template(world, counterparty_name="Foreign consultant, pattern", **pattern(["6540"], "4531"))
    assert_refused(await via_template(world, on_ruta_22, "eu_services"), "VALIDATION_ERROR", template_boxes=["ruta22"], requested_box="ruta21")
    assert booked(await via_template(world, on_ruta_22, "non_eu_services"))[2] == "non_eu_services"

  async def test_reads_the_box_of_a_learned_purchase_booked_as_its_refund_on_the_credit_side(self, world: Core) -> None:
    learned = await learned_template(world)
    refused = await via_template(world, learned, "non_eu_services", amount=1000)
    assert_refused(refused, "VALIDATION_ERROR", template_boxes=["ruta21"], requested_box="ruta22")
    assert booked(await via_template(world, learned, "eu_services", amount=1000))[2] == "eu_services"

  async def test_reads_the_box_of_a_basis_pair_that_no_cost_line_stands_beside_which_the_booking_keeps_whole(self, world: Core) -> None:
    # The pattern's cost line is a tax line: the pair keeps the whole purchase in ruta 21.
    fields = pattern(["6540"], "4535")
    fields["line_pattern"][0]["type"] = "tax"
    learned = await learned_template(world, **fields)
    _, vat, echo = booked(await via_template(world, learned, "eu_services"))
    assert {"4535", "4598"} <= set(vat)
    assert echo == "eu_services"
    refused = await via_template(world, learned, "non_eu_services")
    assert_refused(refused, "VALIDATION_ERROR", template_boxes=["ruta21"], requested_box="ruta22")

  async def test_offers_no_box_for_a_template_in_ruta_24_which_no_door_can_name(self, world: Core) -> None:
    learned = await learned_template(world, **pattern(["6540"], "4425"))
    message = assert_refused(await via_template(world, learned, "eu_services"), "VALIDATION_ERROR", template_boxes=["ruta24"], requested_box="ruta21")
    assert "Stämmer mallen, ange ingen ruta." in message["sv"]

  async def test_refuses_a_box_for_part_of_a_purchase_the_template_splits_over_two_boxes(self, world: Core) -> None:
    # 5420 reports ruta 22 itself; 6540 takes the pattern's ruta 21 pair.
    await chart(world, k5420=("reverse_charge_non_eu_services", 0.25))
    learned = await learned_template(world, **pattern(["6540", "5420"], "4535"))
    message = assert_refused(await via_template(world, learned, "eu_services"), "VALIDATION_ERROR", template_boxes=["ruta21", "ruta22"], requested_box="ruta21")
    assert message["sv"].startswith("Mallen bokför köpet i rutorna 21 och 22, ")
    assert " ange ingen ruta." in message["sv"]

  async def test_reads_a_momskod_on_the_basis_account_itself_as_the_momsdeklaration_does(self, world: Core) -> None:
    # The company reports 4535 in ruta 22: it_saas_eu's pair then lands there.
    await chart(world, k4535=("reverse_charge_non_eu_services", 0.25))
    refused = await via_template(world, {"template_id": "it_saas_eu"}, "eu_services")
    assert_refused(refused, "VALIDATION_ERROR", template_boxes=["ruta22"], requested_box="ruta21")

  async def test_refuses_a_box_beside_a_template_that_books_no_reverse_charge_purchase(self, world: Core) -> None:
    # A reverse-charge sale declares no purchase box.
    sale = {"template_id": "revenue_eu_services"}
    message = assert_refused(
      await via_template(world, sale, "eu_services", amount=1000),
      "VALIDATION_ERROR",
      field="reverse_charge_kind",
      template_id="revenue_eu_services",
      template_boxes=[],
      requested_box="ruta21",
    )
    assert message["sv"].startswith("Mallen bokför inget köp med omvänd betalningsskyldighet")
    assert (await via_template(world, sale, None, amount=1000))["ok"] is True

  async def test_books_the_templates_own_box_when_none_is_named_without_reading_one_off_the_underlag(self, world: Core) -> None:
    assert booked(await via_template(world, {"template_id": "it_saas_non_eu"}, None)) == ("5420", ["2645", "2614", "4531", "4598"], None)

  async def test_reads_the_box_an_account_reports_through_its_momskod_as_the_booking_settles_it(self, world: Core) -> None:
    # The company reports 5420 in ruta 22 itself: it_saas_eu then books ruta 22, not its pair's ruta 21.
    await chart(world, k5420=("reverse_charge_non_eu_services", 0.25))
    refused = await via_template(world, {"template_id": "it_saas_eu"}, "eu_services")
    assert_refused(refused, "VALIDATION_ERROR", template_boxes=["ruta22"], requested_box="ruta21")
    own = await via_template(world, {"template_id": "it_saas_eu"}, "non_eu_services")
    assert booked(own) == ("5420", ["2645", "2614"], "non_eu_services")

  async def test_books_the_box_it_names_when_the_template_books_it_and_the_preview_echoes_the_box_booked(self, world: Core) -> None:
    goods = await via_template(world, {"template_id": "goods_purchase_eu"}, "eu_goods")
    assert booked(goods) == ("4515", ["2645", "2614"], "eu_goods")
    saas = await via_template(world, {"template_id": "it_saas_non_eu"}, "non_eu_services")
    assert booked(saas) == ("5420", ["2645", "2614", "4531", "4598"], "non_eu_services")
    learned = await via_template(world, await learned_template(world), "eu_services")
    assert booked(learned) == ("6540", ["2645", "2614", "4535", "4598"], "eu_services")
