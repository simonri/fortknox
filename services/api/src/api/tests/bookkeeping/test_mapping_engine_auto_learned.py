"""lib/bookkeeping/__tests__/mapping-engine-auto-learned.test.ts (new at f55bc8614): auto-learned mapping rows
("Learned: <merchant>", source 'auto') and the company switch BOOKING_PRECEDENT_COMPANY_IDS. Off, every row is written
and read as before; on, no booking writes one and evaluateMappingRules reads none, while a row a person described and
the system defaults stay. A counterparty rule the company switched off silences the auto-learned row of the same
booking.

The rows are mapping_rules and categorization_templates rows of the seeded company; findCounterpartyTemplate is
replaced as the TS mocked it. The cases on head-only names reach them through the module (getattr), so the file
collects while mapping-engine.ts and counterparty-templates.ts are behind the pin. Where the TS read the switched-off
rules query off its recording mock (eq company_id, is_active false; no categorization_templates read for a described
row), these assert what the evaluation answers and, for the described row, that no statement read
categorization_templates.
"""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping import counterparty_templates, mapping_engine
from api.bookkeeping.mapping_engine import evaluate_mapping_rules, save_user_mapping_rule
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.settings import settings
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.bookkeeping.mapping_fakes import insert_rule, make_transaction
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MAPPING_ENGINE_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/mapping-engine.ts", "auto-learned rows behind BOOKING_PRECEDENT_COMPANY_IDS and switched-off rules"
)
COUNTERPARTY_HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "readSwitchedOffRulesByName")

COMPANY = "company-1"
OTHER = "company-2"


def rule(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "rule-learned",
    "user_id": None,
    "company_id": COMPANY,
    "rule_name": "Learned: Clas Ohlson",
    "rule_type": "merchant_name",
    "priority": 10,
    "mcc_codes": None,
    "merchant_pattern": "Clas Ohlson",
    "description_pattern": None,
    "amount_min": None,
    "amount_max": None,
    "debit_account": "5410",
    "credit_account": "1930",
    "vat_treatment": None,
    "vat_debit_account": None,
    "vat_credit_account": None,
    "risk_level": "NONE",
    "default_private": False,
    "requires_review": False,
    "confidence_score": D("0.95"),
    "capitalization_threshold": None,
    "capitalized_debit_account": None,
    "is_active": True,
    "source": "auto",
    "user_description": None,
    "template_id": None,
    "created_at": "2026-01-01",
    "updated_at": "2026-01-01",
    **overrides,
  }


def learned() -> dict[str, Any]:
  return rule()


def described() -> dict[str, Any]:
  return rule(
    id="rule-described",
    rule_name="Described: Clas Ohlson",
    priority=5,
    debit_account="6110",
    confidence_score=D("0.98"),
    source="user_description",
    user_description="kontorsmaterial",
  )


def system_default() -> dict[str, Any]:
  return rule(id="rule-system", company_id=None, rule_name="System: hardware", priority=80, debit_account="5460")


def stored() -> list[dict[str, Any]]:
  return [described(), learned(), system_default()]


def ids(rules: list[dict[str, Any]]) -> list[str]:
  return [r["id"] for r in rules]


def expense() -> dict[str, Any]:
  return make_transaction(amount=-299, merchant_name="Clas Ohlson", counterparty_iban=None)


_ROW_COLUMNS = ("rule_name", "priority", "merchant_pattern", "debit_account", "credit_account", "confidence_score", "source", "user_description")


async def insert(session: AsyncSession, s: Seeded, row: dict[str, Any]) -> str:
  """The fixture row as a row of the table: the seeded company's (a system default stays company-less), a fresh id."""
  company_id = s.company_id if row["company_id"] is not None else None
  return str(await insert_rule(session, company_id, rule_type="merchant_name", **{c: row[c] for c in _ROW_COLUMNS}))


async def insert_paused_rule(session: AsyncSession, s: Seeded, counterparty: str = "clas ohlson") -> None:
  """The counterparty rule the booking learned beside the auto-learned row, paused in Regler after it."""
  template = await insert_template(
    session, s.company_id, counterparty_name=counterparty, counterparty_aliases=[counterparty], debit_account="5410", is_active=False
  )
  await session.execute(
    text("UPDATE categorization_templates SET mode = 'paused', paused_at = '2026-06-01T00:00:00+00:00' WHERE id = CAST(:id AS uuid)"),
    {"id": template["id"]},
  )


class Found:
  def __init__(self) -> None:
    self.match: CounterpartyTemplateMatch | None = None


@pytest.fixture
def found(monkeypatch: pytest.MonkeyPatch) -> Found:
  fake_currency_owner_stubs(monkeypatch)
  state = Found()

  async def find_counterparty_template(*_: Any) -> CounterpartyTemplateMatch | None:
    return state.match

  monkeypatch.setattr(counterparty_templates, "find_counterparty_template", find_counterparty_template)
  return state


def switch_on(monkeypatch: pytest.MonkeyPatch, company: str = COMPANY) -> None:
  monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", company, raising=False)


async def evaluate(session: AsyncSession, s: Seeded) -> Any:
  return await evaluate_mapping_rules(session, s.company_id, expense(), "aktiebolag")


async def rules_of(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  result = await session.execute(text("SELECT * FROM mapping_rules WHERE company_id = :c ORDER BY priority, rule_name"), {"c": s.company_id})
  return [dict(row) for row in result.mappings()]


def counterparty_match(debit_account: str) -> CounterpartyTemplateMatch:
  template = make_categorization_template(counterparty_name="clas ohlson", debit_account=debit_account, vat_treatment=None, confidence=D("0.9"))
  return CounterpartyTemplateMatch(template, "exact_alias", D("0.9"))


# ── isAutoLearnedMappingRule ─────────────────────────────────────────────────────────────────────────────────────


class TestIsAutoLearnedMappingRule:
  @MAPPING_ENGINE_HEAD
  async def test_is_a_company_row_with_the_auto_learned_source_never_a_described_row_or_a_system_default(self) -> None:
    is_auto_learned = mapping_engine.is_auto_learned_mapping_rule  # type: ignore[attr-defined]
    assert mapping_engine.AUTO_LEARNED_MAPPING_SOURCE == "auto"  # type: ignore[attr-defined]
    assert is_auto_learned(learned()) is True
    assert is_auto_learned(described()) is False
    # A system default keeps the column's default source and is still not one.
    assert is_auto_learned(system_default()) is False


# ── mappingRulesRead ─────────────────────────────────────────────────────────────────────────────────────────────


class TestMappingRulesRead:
  @MAPPING_ENGINE_HEAD
  async def test_switch_off_hands_back_every_row_in_order(self) -> None:
    assert mapping_engine.reads_auto_learned_mapping_rules(COMPANY) is True  # type: ignore[attr-defined]
    assert ids(mapping_engine.mapping_rules_read(COMPANY, stored())) == ["rule-described", "rule-learned", "rule-system"]  # type: ignore[attr-defined]

  @MAPPING_ENGINE_HEAD
  async def test_switch_on_leaves_out_the_auto_learned_rows_of_the_company_and_nothing_else(self, monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch)
    assert mapping_engine.reads_auto_learned_mapping_rules(COMPANY) is False  # type: ignore[attr-defined]
    assert ids(mapping_engine.mapping_rules_read(COMPANY, stored())) == ["rule-described", "rule-system"]  # type: ignore[attr-defined]

  @MAPPING_ENGINE_HEAD
  async def test_the_switch_of_one_company_leaves_another_company_as_it_was(self, monkeypatch: pytest.MonkeyPatch) -> None:
    switch_on(monkeypatch, OTHER)
    assert mapping_engine.reads_auto_learned_mapping_rules(COMPANY) is True  # type: ignore[attr-defined]
    assert len(mapping_engine.mapping_rules_read(COMPANY, stored())) == 3  # type: ignore[attr-defined]


# ── saveUserMappingRule ──────────────────────────────────────────────────────────────────────────────────────────


class TestSaveUserMappingRule:
  async def test_switch_off_a_booking_without_a_description_writes_the_auto_learned_row(self, session: AsyncSession, found: Found) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "Clas Ohlson", "5410", "1930", False)
    [row] = await rules_of(session, s)
    assert (row["company_id"], row["rule_name"], row["source"], row["priority"], row["confidence_score"]) == (
      s.company_id,
      "Learned: Clas Ohlson",
      "auto",
      10,
      D("0.95"),
    )

  @MAPPING_ENGINE_HEAD
  async def test_switch_on_a_booking_without_a_description_writes_nothing_and_deletes_nothing(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "Telia", "6211", "1930", False)  # a row stored before the switch
    switch_on(monkeypatch, str(s.company_id))
    await save_user_mapping_rule(session, s.company_id, "Clas Ohlson", "5410", "1930", False)
    assert [row["rule_name"] for row in await rules_of(session, s)] == ["Learned: Telia"]

  async def test_switch_on_a_described_rule_is_still_saved_replacing_the_earlier_description(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "Clas Ohlson", "5410", "1930", False)
    await save_user_mapping_rule(session, s.company_id, "Clas Ohlson", "6110", "1930", False, "an earlier description")
    switch_on(monkeypatch, str(s.company_id))
    await save_user_mapping_rule(session, s.company_id, "Clas Ohlson", "6110", "1930", False, "kontorsmaterial", "office_supplies")
    # The delete reaches only the described rows (source 'user_description'): the learned row stays.
    assert [(row["rule_name"], row["source"], row["priority"], row["template_id"]) for row in await rules_of(session, s)] == [
      ("Described: Clas Ohlson", "user_description", 5, "office_supplies"),
      ("Learned: Clas Ohlson", "auto", 10, None),
    ]


# ── evaluateMappingRules: its first step ─────────────────────────────────────────────────────────────────────────


class TestEvaluateFirstStep:
  async def test_switch_off_the_auto_learned_row_books_the_row_as_before(self, session: AsyncSession, found: Found) -> None:
    s = await seed_company(session)
    rule_id = await insert(session, s, learned())
    result = await evaluate(session, s)
    assert (str(result["rule"]["id"]), result["debit_account"]) == (rule_id, "5410")

  @MAPPING_ENGINE_HEAD
  async def test_switch_on_the_auto_learned_row_is_not_read_and_the_row_falls_through(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    switch_on(monkeypatch, str(s.company_id))
    await insert(session, s, learned())
    result = await evaluate(session, s)
    assert (result["rule"], result["confidence"], result["requires_review"]) == (None, D("0.1"), True)

  @MAPPING_ENGINE_HEAD
  async def test_switch_on_the_counterparty_rule_answers_where_the_auto_learned_row_used_to(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    switch_on(monkeypatch, str(s.company_id))
    found.match = counterparty_match("6110")
    await insert(session, s, learned())
    result = await evaluate(session, s)
    assert (result["rule"], result["debit_account"]) == (None, "6110")

  @pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
  async def test_a_described_row_answers_first_before_a_counterparty_rule(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch, on: bool
  ) -> None:
    s = await seed_company(session)
    if on:
      switch_on(monkeypatch, str(s.company_id))
    found.match = counterparty_match("5460")
    rule_id = await insert(session, s, described())
    await insert(session, s, learned())
    result = await evaluate(session, s)
    assert (str(result["rule"]["id"]), result["debit_account"]) == (rule_id, "6110")

  @pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
  async def test_a_system_default_still_answers(self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    s = await seed_company(session)
    if on:
      switch_on(monkeypatch, str(s.company_id))
    rule_id = await insert(session, s, system_default())
    result = await evaluate(session, s)
    assert (str(result["rule"]["id"]), result["debit_account"]) == (rule_id, "5460")


# ── mappingRulesBesideSwitchedOff ────────────────────────────────────────────────────────────────────────────────


def off(names: list[str], **over: Any) -> dict[str, list[dict[str, Any]]]:
  """Switched-off rules by name; by default money out (D 5410 / K 1930), as the learned row."""
  return {name: [{"debit_account": "5410", "credit_account": "1930", **over}] for name in names}


def beside(rules: list[dict[str, Any]], switched_off: dict[str, list[dict[str, Any]]]) -> list[str]:
  return ids(mapping_engine.mapping_rules_beside_switched_off(rules, switched_off))  # type: ignore[attr-defined]


class TestMappingRulesBesideSwitchedOff:
  @MAPPING_ENGINE_HEAD
  async def test_no_switched_off_rule_every_rule_it_was_handed_in_order(self) -> None:
    assert beside(stored(), {}) == ["rule-described", "rule-learned", "rule-system"]

  @MAPPING_ENGINE_HEAD
  async def test_a_switched_off_rule_named_by_the_learned_text_silences_the_learned_row_and_nothing_else(self) -> None:
    assert beside(stored(), off(["clas ohlson"])) == ["rule-described", "rule-system"]

  @MAPPING_ENGINE_HEAD
  async def test_reads_the_learned_pattern_back_as_the_text_it_was_learned_from_and_normalizes_it_as_a_key(self) -> None:
    card = rule(id="rule-card", merchant_pattern=r"KORT             FACEBK \*27MAE32 71")
    assert beside([card], off(["kort             facebk *27mae32 71"])) == []
    shop = rule(id="rule-shop", merchant_pattern="Shop payout AB")
    assert beside([shop], off(["shop payout"])) == []

  @MAPPING_ENGINE_HEAD
  async def test_a_switched_off_rule_of_a_near_name_silences_nothing(self) -> None:
    # The link is the name, never a fuzzy match.
    telia = rule(id="rule-telia", merchant_pattern="TELIA")
    assert beside([telia], off(["tele2"])) == ["rule-telia"]

  @MAPPING_ENGINE_HEAD
  async def test_a_row_learned_from_a_booking_by_hand_after_the_pause_is_silenced_too(self) -> None:
    rebooked = rule(id="rule-rebooked", created_at="2026-07-01T00:00:00+00:00")
    assert beside([learned(), rebooked], off(["clas ohlson"])) == []

  @MAPPING_ENGINE_HEAD
  async def test_a_rule_switched_off_on_one_direction_leaves_the_row_learned_the_other_way_round(self) -> None:
    payout = rule(id="rule-payout", debit_account="1930", credit_account="3001")
    assert beside([learned(), payout], off(["clas ohlson"])) == ["rule-payout"]
    assert beside([learned(), payout], off(["clas ohlson"], debit_account="1930", credit_account="3001")) == ["rule-learned"]


# ── the link, from what the two writers store for one booking ───────────────────────────────────────────────────


class TestTheLink:
  @MAPPING_ENGINE_HEAD
  @COUNTERPARTY_HEAD
  async def test_the_counterparty_rule_and_the_learned_row_of_one_booking_are_linked_and_a_pause_silences_the_row(
    self, session: AsyncSession, found: Found
  ) -> None:
    s = await seed_company(session)
    payout = make_transaction(amount=8180.1, merchant_name="Shop payout", description="Shop payout 000123", original_description="Shop payout 000123")
    await save_user_mapping_rule(session, s.company_id, "Shop payout", "1930", "3001", False)
    await counterparty_templates.upsert_counterparty_template(
      session,
      s.company_id,
      payout,
      {"debit_account": "1930", "credit_account": "3001", "vat_lines": [], "confidence": 1, "requires_review": False},
      "user_approved",
    )
    [learned_row] = await rules_of(session, s)
    # The rule as the table holds it once paused, read back by name.
    paused = await session.execute(
      text("UPDATE categorization_templates SET is_active = false, paused_at = '2026-06-01T00:00:00+00:00' WHERE company_id = :c RETURNING id"),
      {"c": s.company_id},
    )
    assert len(paused.all()) == 1
    by_name = await counterparty_templates.read_switched_off_rules_by_name(session, s.company_id)  # type: ignore[attr-defined]
    assert mapping_engine.mapping_rules_beside_switched_off([learned_row], by_name) == []  # type: ignore[attr-defined]


# ── evaluateMappingRules: a counterparty rule the company paused ────────────────────────────────────────────────


class TestEvaluatePausedCounterpartyRule:
  @MAPPING_ENGINE_HEAD
  @COUNTERPARTY_HEAD
  async def test_silences_the_auto_learned_row_and_the_row_falls_through_to_the_later_steps(self, session: AsyncSession, found: Found) -> None:
    s = await seed_company(session)
    await insert(session, s, learned())
    await insert_paused_rule(session, s)
    result = await evaluate(session, s)
    assert (result["rule"], result["requires_review"]) == (None, True)

  async def test_a_paused_rule_of_another_counterparty_silences_nothing(self, session: AsyncSession, found: Found) -> None:
    s = await seed_company(session)
    rule_id = await insert(session, s, learned())
    await insert_paused_rule(session, s, "sydkraft")
    assert str((await evaluate(session, s))["rule"]["id"]) == rule_id

  async def test_a_described_row_still_answers_and_the_switched_off_rules_are_not_read_for_it(
    self, session: AsyncSession, found: Found, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    rule_id = await insert(session, s, described())
    await insert(session, s, learned())
    await insert_paused_rule(session, s)
    statements: list[str] = []
    original = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(" ".join(str(statement).split()))
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert str((await evaluate(session, s))["rule"]["id"]) == rule_id
    # findCounterpartyTemplate is faked, so a read of categorization_templates would be the switched-off rules'.
    assert not any("categorization_templates" in sql for sql in statements)
