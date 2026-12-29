"""Parity of corporate.api.04 (part 2) with Accounted: the aktiebok grown entry by entry, what its printouts say, and how a typed name finds
a register person. docs/port/tools/parity/record_corporate_api04_registers.py records the fixtures."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.corporate import pdf, pdf_data, people
from api.corporate import register_state as state
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff
from api.tests.parity.corporate.printed import printed_pages, printed_texts

type Event = Mapping[str, Any]


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/registers_{name}.expected.json.gz").cases
  assert cases
  return cases


def _answer(check: Callable[[], Any]) -> Any:
  try:
    return check()
  except state.ShareRegisterError as e:
    return {"code": e.code, "message": str(e), "event_number": e.event_number}


def _grown(candidates: Sequence[Event]) -> tuple[list[Event], list[Any]]:
  events: list[Event] = []
  refusals = []

  def taken(candidate: Event) -> None:
    if candidate["corrects_event_id"]:
      state.check_correction(events, candidate["corrects_event_id"])
    state.replay_share_register([*events, candidate])

  for candidate in candidates:
    refused = _answer(lambda candidate=candidate: taken(candidate))  # type: ignore[misc]
    if refused is None:
      events.append(candidate)
    refusals.append(refused)
  return events, refusals


def test_the_register_replayed() -> None:
  codes, problems = set(), 0
  for case in _cases("replay"):
    candidates, stored, classes, as_of = case.args
    events, refusals = _grown(candidates)
    now = state.replay_share_register(events)
    collected = state.replay_share_register([*events, *stored], notes="collect")
    result = {
      "refusals": refusals,
      "now": now,
      "as_of": _answer(lambda events=events, as_of=as_of: state.replay_share_register(events, as_of)),  # type: ignore[misc]
      "collected": collected,
      "summary": state.summarize_holdings(now["ranges"], classes),
      "next": state.next_free_share_number(now["ranges"]),
    }
    assert not parity_diff(result, case.result, str(candidates)[:300])
    codes |= {refused["code"] for refused in refusals if refused}
    problems += len(collected["note_problems"])
  assert len(codes) == 5
  assert problems > 50


def test_what_the_printouts_say() -> None:
  rows = certificates = 0
  for case in _cases("documents"):
    (given,) = case.args
    events, _ = _grown(given["candidates"])
    parties, classes = {p["party_id"]: p for p in given["parties"]}, given["classes"]
    replayed = state.replay_share_register(events)
    register = {"as_of": given["as_of"], "classes": classes, "events": events, "parties": parties, "replay": replayed}
    register["summary"] = state.summarize_holdings(replayed["ranges"], classes)
    roles, company, full = given["roles"], given["company"], given["full"]
    printed: dict[str, Any] = {"full_personnummer": full, "generated_at": given["generated_at"]}

    aktiebok = pdf_data.build_aktiebok_pdf_data(register, roles, company, **printed)
    assert not parity_diff(aktiebok, case.result["aktiebok"], "aktiebok")
    assert printed_pages(pdf.render_aktiebok_html(aktiebok)) == case.result["aktiebok_pages"]
    rows += len(aktiebok["rows"])

    for party_id, expected, pages in zip(parties, case.result["extracts"], case.result["extract_pages"], strict=True):
      extract = pdf_data.build_holder_extract_data(register, party_id, company, **printed)
      assert extract is not None
      assert not parity_diff(extract, expected, party_id)
      assert printed_pages(pdf.render_holder_extract_html(extract)) == pages

    for event, expected, pages in zip(events, case.result["aktiebrev"], case.result["aktiebrev_pages"], strict=True):
      on_issue = state.replay_share_register(events, event["event_date"])
      brev = pdf_data.build_aktiebrev_data(event, register, on_issue, roles, company, full)
      assert not parity_diff(brev, expected, event["id"])
      if brev is not None:
        certificates += 1
        assert printed_texts(pdf.render_aktiebrev_html(brev)) == pages
  assert rows > 100
  assert certificates > 20


def test_whom_a_name_means() -> None:
  matched = set()
  for case in _cases("names"):
    register, typed = case.args
    match = people.match_register_person([{"id": number, "display_name": name} for number, name in enumerate(register)], typed)
    result = {
      "words": people.person_name_words(typed),
      "match": match["id"] if match else None,
      "foreign": people.mask_foreign_id(typed),
      "category": pdf_data.company_category(typed),
    }
    assert not parity_diff(result, case.result, str(case.args))
    matched.add(result["match"] is None)
  assert matched == {True, False}
