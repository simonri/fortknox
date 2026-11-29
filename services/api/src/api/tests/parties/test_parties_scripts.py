"""parties.script.01: the shadow evaluations' model paths, the read-only draws on real Postgres, and the customer
personnummer repair (scripts/parties/*, scripts/repair-customer-personal-number-in-org-number.ts).

Accounted had no tests of these scripts (0 cases). The rules-only reports are pinned byte for byte against the TS in
api/tests/parity/parties/test_parity_scripts.py; these cases cover what that cannot run: the model selectors (a fake
service in place of the AI provider), the SQL draws (their SQL kept verbatim, the key function swapped for the Python
normalizer) and the repair's writes, guarded on the exact org_number value.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.ai.types import AiUsage, GenerateStructuredRequest, GenerateStructuredResult
from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.cli.parties import app
from api.customers import personal_number_repair as repair_module
from api.customers.personal_number_repair import repair_customer_personal_numbers
from api.parties import eval_preclassifier, eval_selection
from api.parties.golden_draws import draw_golden_set, draw_selection_gold
from api.salary import service as salary
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_company_member,
  insert_document,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  seed_company,
)
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner


class FakeAi:
  """generate_structured answering from a queue: a value, or an exception to raise."""

  def __init__(self, answers: list[Any], model: str = "anthropic/claude-sonnet-5") -> None:
    self.answers = answers
    self.model = model
    self.requests: list[GenerateStructuredRequest] = []

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    self.requests.append(req)
    answer = self.answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    return GenerateStructuredResult(value=answer, model=self.model, usage=AiUsage(input_tokens=100, output_tokens=7))


def _jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
  path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
  return path


def _golden(n: int) -> list[dict[str, Any]]:
  labels = ["party", "category", "payroll", "bank"]
  return [
    {
      "id": i,
      "stratum": "tail",
      "k": f"leverantör {i}",
      "example": f"Leverantör {i}",
      "n": 3,
      "cos": 1,
      "acct": "6540" if i % 2 else None,
      "sek": 10,
      "label": labels[i % 4],
    }
    for i in range(1, n + 1)
  ]


# ── eval-preclassifier, the model variants ──────────────────────────────────────────────────────────────────────────


class TestEvalPreclassifierModel:
  @pytest.mark.asyncio
  async def test_zero_and_few_shot_batches_label_only_the_asked_ids_once(self, tmp_path: Path) -> None:
    rows = _golden(24)
    gs = eval_preclassifier.load_golden(str(_jsonl(tmp_path / "g.jsonl", rows)))
    scored = [r["id"] for r in gs.eval_rows]
    assert len(scored) == 4
    # Per variant one batch of 4: an unknown id, a duplicate (the first wins) and a missing id.
    answer = {
      "labels": [{"id": scored[0], "label": "party"}, {"id": scored[0], "label": "bank"}, {"id": 999, "label": "party"}, {"id": scored[1], "label": "category"}]
    }
    fake = FakeAi([answer, answer])
    lines: list[str] = []
    report = await eval_preclassifier.run(
      golden=str(tmp_path / "g.jsonl"), out=str(tmp_path / "r.json"), batch_size=25, run_llm=True, log=lines.append, service=fake
    )

    zero, few = fake.requests
    assert zero.tier == "assistant" and zero.max_tokens == 4096 and zero.schema.name == "key_labels"
    assert zero.system == eval_preclassifier.SYSTEM
    assert zero.prompt.startswith("Märk följande 4 nycklar:\nid ")
    assert few.prompt.startswith("Så här har grundaren märkt tjugo andra nycklar; följ samma bedömning:\n")
    assert few.prompt.count(" => ") == 20
    # describe(): the BAS name follows the account, '?' and an empty name when there is none.
    assert f"konto 6540 {eval_preclassifier.bas_name('6540')} | 3 verifikat | 1 bolag" in few.prompt and eval_preclassifier.bas_name("6540")
    assert "konto ?  | 3 verifikat" in few.prompt

    for variant in ("model_zero_shot", "model_few_shot"):
      section = report[variant]
      assert section["model"] == "anthropic/claude-sonnet-5"
      assert section["usages"] == [{"inputTokens": 100, "outputTokens": 7, "cacheCreationInputTokens": None, "cacheReadInputTokens": None}]
      predicted = {c["id"]: c["predicted"] for c in section["confusions"]}
      assert predicted.get(scored[2], "absent") is None  # never labelled: null, counted as a miss
    assert lines[1] == "zero_shot: batch 1 done (2/4 labelled)"
    assert lines[2] == "few_shot: batch 1 done (2/4 labelled)"
    assert lines[-1] == f"report: {tmp_path / 'r.json'}"
    assert [line.split()[0] for line in lines[3:6]] == ["rules_v0", "model_zero_shot", "model_few_shot"]

  @pytest.mark.asyncio
  async def test_a_failed_call_is_retried_once_then_raised(self, tmp_path: Path) -> None:
    path = _jsonl(tmp_path / "g.jsonl", _golden(22))
    ok = {"labels": []}
    fake = FakeAi([RuntimeError("timeout"), ok, {"labels": [{"id": "1", "label": "party"}]}, ValueError("still bad")])
    with pytest.raises(ValueError, match="still bad"):
      await eval_preclassifier.run(golden=str(path), out=str(tmp_path / "r.json"), batch_size=25, run_llm=True, log=lambda _: None, service=fake)
    # zero-shot: a failure then an answer; few-shot: a schema failure (a string id) then the re-raised failure.
    assert len(fake.requests) == 4
    assert not (tmp_path / "r.json").exists()

  def test_the_response_schema_matches_zod(self) -> None:
    assert eval_preclassifier.parse_response({"labels": [{"id": 3.0, "label": "bank", "extra": 1}]}) == [(3, "bank")]
    for bad in (
      {"labels": [{"id": 1.5, "label": "bank"}]},
      {"labels": [{"id": "1", "label": "bank"}]},
      {"labels": [{"id": 1, "label": "vendor"}]},
      {"labels": None},
      [],
    ):
      with pytest.raises(ValueError):
        eval_preclassifier.parse_response(bad)

  def test_the_split_drops_unknown_labels_and_takes_the_twenty_lowest_md5_keys(self, tmp_path: Path) -> None:
    rows = [*_golden(25), {"id": 26, "k": "x", "label": "vendor"}]
    gs = eval_preclassifier.load_golden(str(_jsonl(tmp_path / "g.jsonl", rows)))
    assert len(gs.rows) == 25
    expected = [r["id"] for r in sorted(rows[:25], key=lambda r: eval_preclassifier.md5_hex(r["k"]))[:20]]
    assert gs.example_ids == expected
    assert [r["id"] for r in gs.eval_rows] == [r["id"] for r in rows[:25] if r["id"] not in expected]


# ── eval-selection, the model selector ──────────────────────────────────────────────────────────────────────────────


def _anchor(rn: int, orgs: list[str]) -> dict[str, Any]:
  return {
    "rn": rn,
    "anchor_k": "levfakt fortnox",
    "anchor_example": "Levfakt Fortnox",
    "anchor_n": 4,
    "anchor_acct": None,
    "anchor_org": "5560000001",
    "candidates": [{"k": f"fortnox {i}", "example": "Fortnox", "n": 2, "acct": "6540", "org": org, "sim": 0.5 if i else 1} for i, org in enumerate(orgs)],
  }


class TestEvalSelectionModel:
  @pytest.mark.asyncio
  async def test_one_based_indices_become_pairs_deduplicated_and_in_range(self, tmp_path: Path) -> None:
    path = _jsonl(tmp_path / "s.jsonl", [_anchor(1, ["5560000001", "5560000002", "5560000001"]), _anchor(2, ["5560000009"])])
    fake = FakeAi([{"same": [1, 1, 2, 6]}, RuntimeError("flaky"), {"same": []}])
    lines: list[str] = []
    report = await eval_selection.run(gold=str(path), out=str(tmp_path / "r.json"), limit=300, run_llm=True, log=lines.append, service=fake)
    model = report["model_zero_shot"]
    # Anchor 1: picks 0 and 1 (6 is out of range); truth 0 and 2. Anchor 2: none picked, none true.
    assert (model["pairs"], model["pair_precision"], model["pair_recall"]) == (4, 0.5, 0.5)
    assert model["false_merges"] == [{"anchor": "levfakt fortnox", "candidate": "fortnox 1", "sim": 0.5}]
    assert model["missed"] == [{"anchor": "levfakt fortnox", "candidate": "fortnox 2", "sim": 0.5}]
    assert (model["anchor_exact"], model["none_precision"], model["none_recall"]) == (0.5, 1, 1)
    assert len(fake.requests) == 3
    req = fake.requests[0]
    assert (req.tier, req.max_tokens, req.schema.name) == ("assistant", 512, "same_party")
    assert req.prompt == (
      'Ankare: "levfakt fortnox" (exempel "Levfakt Fortnox", konto ?, 4 verifikat)\n'
      + "Kandidater:\n"
      + '[1] "fortnox 0" (exempel "Fortnox", konto 6540, 2 verifikat, textlikhet 1)\n'
      + '[2] "fortnox 1" (exempel "Fortnox", konto 6540, 2 verifikat, textlikhet 0.5)\n'
      + '[3] "fortnox 2" (exempel "Fortnox", konto 6540, 2 verifikat, textlikhet 0.5)\n'
      + "Vilka kandidater är samma organisation som ankaret? Svara med index, eller tom lista."
    )
    assert lines[0] == "anchors 2, pairs 4, anchors with no true match 1"

  @pytest.mark.asyncio
  async def test_without_llm_no_call_is_made(self, tmp_path: Path) -> None:
    path = _jsonl(tmp_path / "s.jsonl", [_anchor(1, ["5560000001"])])
    fake = FakeAi([])
    report = await eval_selection.run(gold=str(path), out=None, limit=300, run_llm=False, log=lambda _: None, service=fake)
    assert "model_zero_shot" not in report and fake.requests == []
    assert (tmp_path / "s.eval.json").exists()

  def test_the_response_schema_matches_zod(self) -> None:
    assert eval_selection.parse_response({"same": [1, 6.0]}) == [1, 6]
    for bad in ({"same": [0]}, {"same": [7]}, {"same": ["1"]}, {"same": [1.5]}, {}):
      with pytest.raises(ValueError):
        eval_selection.parse_response(bad)


# ── the draws, on real Postgres ─────────────────────────────────────────────────────────────────────────────────────


async def _entry(session: AsyncSession, seeded: Seeded, number: int, description: str, account: str = "6540", amount: int = 100) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=number,
    description=description,
    source_type="import",
    lines=(Line(account, debit_amount=amount), Line("1930", credit_amount=amount)),
  )


async def _company(session: AsyncSession, name: str, org_number: str | None = None) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=name)
  await insert_company_member(session, company_id, user_id)
  if org_number:
    await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company_id})
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def _supplier_doc(
  session: AsyncSession, seeded: Seeded, entry_id: UUID | None, org: str, bankgiro: str | None = None, created: date | None = None
) -> None:
  doc = await insert_document(session, seeded, entry_id)
  supplier: dict[str, str] = {"orgNumber": org}
  if bankgiro:
    supplier["bankgiro"] = bankgiro
  await session.execute(
    text("UPDATE document_attachments SET extracted_data = CAST(:x AS jsonb), created_at = COALESCE(CAST(:at AS timestamptz), created_at) WHERE id = :id"),
    {"x": json.dumps({"supplier": supplier}), "at": created, "id": doc},
  )


@pytest.mark.asyncio
class TestDraws:
  async def test_the_golden_draw_keys_with_the_python_normalizer_and_skips_sandbox_tenants(self, session: AsyncSession) -> None:
    real = await seed_company(session)
    sandbox = await _company(session, "Sandlådan Demo AB")
    for i, description in enumerate(["Levfakt Loopia AB 12345", "Levfakt Loopia AB 67890", "Levfakt Loopia AB"], start=1):
      await _entry(session, real, i, description, amount=100 * i)
    await _entry(session, real, 4, "Inköp av varor")  # only once: below the 3-voucher floor
    for i in range(1, 4):
      await _entry(session, sandbox, i, "Levfakt Sandbox AB")
    # A bankgiro change: two established bankgiro numbers for one org number (each on two documents), 30 days apart.
    for bg, day in (("1234567", 1), ("1234567", 2), ("7654321", 30), ("7654321", 31)):
      await _supplier_doc(session, real, None, "556677-8899", bg, date(2026, 1, day))
    await _supplier_doc(session, real, None, "5566778800", "111-2222")
    await _supplier_doc(session, real, None, "5566778800", "111-2222")

    keys, base_rate = await draw_golden_set(session)

    key = normalize_counterparty_name("Levfakt Loopia AB")
    assert key == normalize_counterparty_name("Levfakt Loopia AB 12345")
    assert keys == [
      {
        "stratum": "tail",
        "k": key,
        "example": "Levfakt Loopia AB",
        "n": 3,
        "cos": 1,
        "acct": "6540",
        "sek": 600,
        "variants": ["Levfakt Loopia AB", "Levfakt Loopia AB 12345", "Levfakt Loopia AB 67890"],
      }
    ]
    assert base_rate == {"suppliers_with_established_bg": 2, "suppliers_with_2_established_bgs": 1, "pct": 50, "avg_span_days_when_changed": 30}
    # Nothing persists outside the draw's transaction but the session-local helpers.
    assert await session.scalar(text("SELECT count(*) FROM pg_temp.counterparty_keys")) > 0

  async def test_the_selection_draw_pairs_keys_by_the_documents_org_numbers(self, session: AsyncSession) -> None:
    co = await _company(session, "Bygg AB", "556000-0000")
    descriptions = {
      "Levfakt Fortnox (325)": "5560000001",
      "Levfakt Fortnox Finans": "5560000002",
      "Fortnox AB faktura": "5560000001",
      "Vattenfall Kundservice": "5560000003",
      "Vattenfall Eldistribution": "5560000004",
      "Jämtkraft Elnät": "5560000005",
      "Egen försäljning": "5560000000",  # the company's own org number: the sales side, dropped
    }
    for n, (description, org) in enumerate(descriptions.items(), start=1):
      entry = await _entry(session, co, n, description)
      await _supplier_doc(session, co, entry, org)

    anchors = await draw_selection_gold(session)

    key_org = {normalize_counterparty_name(d): o for d, o in descriptions.items() if o != "5560000000"}
    assert anchors, "the company has six keys over five org numbers, so it qualifies"
    assert [a["rn"] for a in anchors] == sorted(a["rn"] for a in anchors)
    for a in anchors:
      assert key_org[a["anchor_k"]] == a["anchor_org"]
      assert a["anchor_acct"] == "6540" and a["anchor_n"] == 1
      assert 1 <= len(a["candidates"]) <= 6
      sims = [c["sim"] for c in a["candidates"]]
      assert sims == sorted(sims, reverse=True) and all(s >= 0.25 for s in sims)
      for c in a["candidates"]:
        assert c["k"] != a["anchor_k"] and key_org[c["k"]] == c["org"]


# ── the customer personnummer repair ────────────────────────────────────────────────────────────────────────────────

PNR = "19900101-1234"  # personnummer shape (month 01)
ORG = "556677-8899"  # an organisationsnummer: month position 67, never a personnummer


async def _customer(
  session: AsyncSession, seeded: Seeded, org_number: str | None, *, customer_type: str = "individual", personal_number: str | None = None
) -> UUID:
  return await session.scalar(
    text("INSERT INTO customers (user_id, company_id, name, customer_type, org_number, personal_number) VALUES (:u, :c, 'Kund', :t, :o, :p) RETURNING id"),
    {"u": seeded.user_id, "c": seeded.company_id, "t": customer_type, "o": org_number, "p": personal_number},
  )


async def _row(session: AsyncSession, customer_id: UUID) -> tuple[str | None, str | None]:
  row = (await session.execute(text("SELECT org_number, personal_number FROM customers WHERE id = :id"), {"id": customer_id})).one()
  return row[0], row[1]


class _Interfering:
  """The session, with something happening just before the repair's UPDATE of one row: another writer changing the
  row (`changed`) or a statement the database refuses (`refused`)."""

  def __init__(self, session: AsyncSession, *, changed: UUID | None = None, refused: UUID | None = None) -> None:
    self._session = session
    self.changed = changed
    self.refused = refused

  def begin_nested(self) -> Any:
    return self._session.begin_nested()

  async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
    target = str(statement.compile().params.get("id_1")) if getattr(statement, "is_dml", False) else None
    if target and target == str(self.changed):
      await self._session.execute(text("UPDATE customers SET org_number = '19900101-9999' WHERE id = :id"), {"id": self.changed})
    if target and target == str(self.refused):
      await self._session.execute(text("SELECT 1 / 0"))
    return await self._session.execute(statement, *args, **kwargs)


@pytest.mark.asyncio
class TestRepairCustomerPersonalNumber:
  async def _seed(self, session: AsyncSession) -> tuple[Seeded, dict[str, UUID]]:
    seeded = await seed_company(session)
    self.stored = salary.encrypt_personnummer("199001011234")
    ids = {
      "move": await _customer(session, seeded, PNR),
      "clear": await _customer(session, seeded, "199001011234", personal_number=self.stored),
      "org": await _customer(session, seeded, ORG),
      "business": await _customer(session, seeded, PNR, customer_type="swedish_business"),
      "blank": await _customer(session, seeded, None),
    }
    return seeded, ids

  @behind_pin("files", "scripts/repair-customer-personal-number-in-org-number.ts", "customers_individual_no_org_number refuses it")
  async def test_the_dry_run_reports_by_id_and_writes_nothing(self, session: AsyncSession) -> None:
    seeded, ids = await self._seed(session)
    lines: list[str] = []
    result = await repair_customer_personal_numbers(session, confirm=False, target="db:5432", log=lines.append)
    assert lines[0] == "Target: db:5432   mode: DRY RUN (read-only)"
    assert lines[1] == "Individual rows with org_number: 3; personnummer-shaped: 2 across 1 companies (move: 1, clear-duplicate: 1)."
    expected_rows = sorted([(str(ids["move"]), "MOVE "), (str(ids["clear"]), "CLEAR")])
    assert lines[2:4] == [f"  {kind}  customer {cid}  company {seeded.company_id}" for cid, kind in expected_rows]
    assert lines[4] == "Dry run: no writes performed. Re-run with --confirm to apply."
    assert all(PNR not in line and "199001011234" not in line for line in lines)
    assert (result.affected, result.moved, result.cleared) == (2, 0, 0)
    assert await _row(session, ids["move"]) == (PNR, None)

  @behind_pin("files", "scripts/repair-customer-personal-number-in-org-number.ts", "customers_individual_no_org_number refuses it")
  async def test_confirm_moves_encrypts_and_clears_the_duplicate(self, session: AsyncSession) -> None:
    _, ids = await self._seed(session)
    checkpoints: list[int] = []

    async def checkpoint() -> None:
      checkpoints.append(1)

    lines: list[str] = []
    result = await repair_customer_personal_numbers(session, confirm=True, log=lines.append, checkpoint=checkpoint)
    assert lines[0] == "Target:    mode: WRITE (--confirm)"
    assert lines[-1] == "Done. moved: 1, cleared duplicate org_number: 1, skipped (changed underneath): 0."
    assert (result.moved, result.cleared, result.skipped, result.failed) == (1, 1, 0, 0)
    assert len(checkpoints) == 2
    org, encrypted = await _row(session, ids["move"])
    assert org is None and encrypted and PNR not in encrypted
    assert salary.decrypt_personnummer(encrypted) == PNR
    assert await _row(session, ids["clear"]) == (None, self.stored)
    assert await _row(session, ids["org"]) == (ORG, None)
    assert await _row(session, ids["business"]) == (PNR, None)
    # Idempotent: a re-run finds nothing.
    again: list[str] = []
    await repair_customer_personal_numbers(session, confirm=True, log=again.append)
    assert again[1].startswith("Individual rows with org_number: 1; personnummer-shaped: 0 ")

  @behind_pin("files", "scripts/repair-customer-personal-number-in-org-number.ts", "customers_individual_no_org_number refuses it")
  async def test_whitespace_in_the_personnummer_is_dropped_when_moved(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    cid = await _customer(session, seeded, "19900101 1234")
    await repair_customer_personal_numbers(session, confirm=True, log=lambda _: None)
    _, encrypted = await _row(session, cid)
    assert encrypted is not None and salary.decrypt_personnummer(encrypted) == "199001011234"

  @behind_pin("files", "scripts/repair-customer-personal-number-in-org-number.ts", "customers_individual_no_org_number refuses it")
  async def test_a_row_changed_underneath_is_skipped_and_a_refused_row_does_not_stop_the_rest(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    changed = await _customer(session, seeded, PNR)
    refused = await _customer(session, seeded, "19850505-5555")
    stored = salary.encrypt_personnummer("197001010000")
    fine = await _customer(session, seeded, "19700101-0000", personal_number=stored)
    lines: list[str] = []
    warnings: list[str] = []
    result = await repair_customer_personal_numbers(
      _Interfering(session, changed=changed, refused=refused),  # type: ignore[arg-type]
      confirm=True,
      log=lines.append,
      warn=warnings.append,
    )
    assert (result.moved, result.cleared, result.skipped, result.failed) == (0, 1, 1, 1)
    assert len(warnings) == 1 and warnings[0].startswith(f"  FAILED customer {refused}: ") and "division by zero" in warnings[0]
    assert lines[-1] == "Done. moved: 0, cleared duplicate org_number: 1, skipped (changed underneath): 1."
    assert await _row(session, changed) == ("19900101-9999", None)
    assert await _row(session, refused) == ("19850505-5555", None)
    assert await _row(session, fine) == (None, stored)

  @behind_pin("files", "scripts/repair-customer-personal-number-in-org-number.ts", "customers_individual_no_org_number refuses it")
  async def test_the_company_flag_limits_the_run(self, session: AsyncSession) -> None:
    _, ids = await self._seed(session)
    other = await seed_company(session)
    other_id = await _customer(session, other, PNR)
    lines: list[str] = []
    await repair_customer_personal_numbers(session, confirm=True, only_company=str(other.company_id), log=lines.append)
    assert lines[0].endswith(f"   company: {other.company_id}")
    assert (await _row(session, other_id))[0] is None
    assert await _row(session, ids["move"]) == (PNR, None)


class TestRepairCommand:
  def test_confirm_without_the_key_is_refused_before_any_database_work(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repair_module, "encryption_key_configured", lambda: False)
    touched: list[str] = []

    async def no_db(**_kwargs: Any) -> None:
      touched.append("db")

    monkeypatch.setattr("api.cli.parties._repair", no_db)
    result = CliRunner().invoke(app, ["repair-customer-personal-number-in-org-number", "--confirm"])
    assert result.exit_code == 1
    assert repair_module.MISSING_KEY_MESSAGE in result.output
    assert touched == []
    dry = CliRunner().invoke(app, ["repair-customer-personal-number-in-org-number"])
    assert dry.exit_code == 0 and touched == ["db"]

  @pytest.mark.parametrize("name", ["PERSONNUMMER_ENCRYPTION_KEY", "FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY"])
  def test_the_key_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    for n in repair_module.KEY_NAMES:
      monkeypatch.delenv(n, raising=False)
    assert repair_module.encryption_key_configured() is False
    monkeypatch.setenv(name, "k")
    assert repair_module.encryption_key_configured() is True
