"""Port of src/extensions/general/whatsapp-inbox/__tests__/messages-copy.test.ts: what a rewrite of the copy must not quietly break.
Mostly the promise a message makes to the user, not its exact wording."""

import re

import pytest
from api.whatsapp.messages import BotLocale, SwedishCopy, Template, bot_copy

QUESTION = "Gäller hyran kontoret?"
WHY = "Det avgör kontot."
COMPANY = "Bolag A AB"
DASH = re.compile("[\u2013\u2014]")


@pytest.fixture(params=["sv", "en"])
def locale(request: pytest.FixtureRequest) -> BotLocale:
  return request.param


@pytest.fixture
def copy(locale: BotLocale) -> SwedishCopy:
  return bot_copy(locale)


def matches(pattern: str, message: str) -> bool:
  return re.search(pattern, message, re.IGNORECASE) is not None


def is_one_short_line(line: str) -> bool:
  return "\n" not in line and not DASH.search(line) and len(line) <= 120


def test_every_template_has_an_id_of_its_own() -> None:
  ids = [member.value for member in Template.__members__.values()]
  assert len(set(ids)) == len(ids)


class TestM3LinkedMultiCompanySender:
  def test_names_both_ways_to_route_receipts(self, locale: BotLocale, copy: SwedishCopy) -> None:
    message = copy.m3_linked(company_name="Arcim Technology AB", company_count=7)
    # A default company set in the panel, or per receipt, answered right after each one.
    assert matches("standardföretag" if locale == "sv" else "default company", message)
    assert matches("ett kvitto i taget" if locale == "sv" else "one receipt at a time", message)

  def test_keeps_the_routing_guidance_out_of_the_ai_disclosure_paragraph(self, copy: SwedishCopy) -> None:
    message = copy.m3_linked(company_name="Arcim Technology AB", company_count=7)
    [disclosure] = [p for p in message.split("\n\n") if matches(r"AI[- ]assistant|AI-assistent", p)]
    assert not matches("standardföretag|default company", disclosure)

  def test_says_nothing_about_company_routing_when_the_sender_has_one_company(self) -> None:
    message = bot_copy("sv").m3_linked(company_name="Arcim Technology AB", company_count=1)
    assert not matches("standardföretag", message)
    assert "AI-assistent" in message


def test_m22_asks_for_a_resend_without_mentioning_a_code_or_linking(locale: BotLocale, copy: SwedishCopy) -> None:
  message = copy.m22_lookup_retry()
  # Most senders on this path are already linked and just sent a receipt.
  assert not matches("kod" if locale == "sv" else "code", message)
  assert not matches("koppla|Inställningar" if locale == "sv" else "link|Settings", message)
  assert matches("igen" if locale == "sv" else "again", message)


def test_m4_unread_leaves_the_fields_to_the_person_without_asking_for_it_again(locale: BotLocale, copy: SwedishCopy) -> None:
  message = copy.m4_ack_unread()
  assert matches("lästes inte av" if locale == "sv" else "not read", message)
  assert matches("fyll i" if locale == "sv" else "fill in", message)
  assert not matches("skicka" if locale == "sv" else "send", message)
  assert not DASH.search(message)


class TestListQuestionWording:
  @pytest.fixture
  def closing(self, locale: BotLocale) -> str:
    return "Du kan också svara med egna ord." if locale == "sv" else "You can also answer in your own words."

  def test_sends_the_question_as_filed_then_the_why_then_the_closing_line(self, copy: SwedishCopy, closing: str) -> None:
    assert copy.m23_list_question(question=QUESTION, why=WHY) == f"{QUESTION}\n{WHY}\n\n{closing}"
    assert copy.m23_list_question(question=QUESTION, why=None) == f"{QUESTION}\n\n{closing}"
    assert copy.m23_list_question(question=QUESTION) == f"{QUESTION}\n\n{closing}"

  def test_starts_with_the_companys_name_in_bold_on_a_line_of_its_own(self, copy: SwedishCopy, closing: str) -> None:
    assert copy.m23_list_question(question=QUESTION, why=WHY, company=COMPANY) == f"*{COMPANY}*\n{QUESTION}\n{WHY}\n\n{closing}"
    assert copy.m23_list_question(question=QUESTION, company=COMPANY) == f"*{COMPANY}*\n{QUESTION}\n\n{closing}"

  def test_has_no_name_line_without_a_name_and_keeps_the_name_on_one_bold_line(self, copy: SwedishCopy, closing: str) -> None:
    for company in (None, "", "  "):
      assert copy.m23_list_question(question=QUESTION, company=company) == f"{QUESTION}\n\n{closing}"
    assert copy.m23_list_question(question=QUESTION, company=" Bolag *A*\nAB ").split("\n")[0] == "*Bolag A AB*"

  def test_leaves_the_closing_line_out_when_told_to(self, copy: SwedishCopy) -> None:
    assert copy.m23_list_question(question=QUESTION, why=WHY, company=COMPANY, closing=False) == f"*{COMPANY}*\n{QUESTION}\n{WHY}"
    assert copy.m23_list_question(question=QUESTION, closing=False) == QUESTION

  def test_closes_with_one_line_saying_a_written_answer_is_welcome(self, copy: SwedishCopy, closing: str) -> None:
    line = copy.m23_list_question(question=QUESTION).split("\n")[-1]
    assert line == closing
    assert not DASH.search(line)
    assert len(line) <= 60

  def test_fits_the_dont_know_button_in_a_reply_button_title(self, copy: SwedishCopy) -> None:
    assert len(copy.m23_list_dont_know()) <= 20

  def test_answers_in_one_short_line_without_a_dash(self, copy: SwedishCopy) -> None:
    for line in (copy.m24_list_answered(), copy.m24_list_closed(), copy.m25_list_ended(), copy.m26_list_answer_too_long(max_length=1000)):
      assert is_one_short_line(line)

  def test_names_the_limit_when_an_answer_is_too_long(self, copy: SwedishCopy) -> None:
    assert "1000" in copy.m26_list_answer_too_long(max_length=1000)

  def test_sv_says_vet_inte_and_that_nothing_new_is_saved_for_an_ended_question(self) -> None:
    sv = bot_copy("sv")
    assert sv.m23_list_dont_know() == "Vet inte"
    assert "redan" in sv.m25_list_ended()
    assert "inget nytt svar" in sv.m25_list_ended()


class TestRepliesThatLeaveAListQuestionOpen:
  def test_have_their_own_message_ids(self) -> None:
    assert Template.M27_LIST_LATER == "m27_list_later"
    assert Template.M28_LIST_QUESTION_BACK == "m28_list_question_back"

  def test_say_the_question_stays_and_that_an_answer_is_welcome_here(self) -> None:
    assert bot_copy("sv").m27_list_later() == "Okej, frågan ligger kvar. Svara här när du vet."
    assert bot_copy("en").m27_list_later() == "Okay, the question stays open. Answer here when you know."
    assert is_one_short_line(bot_copy("sv").m27_list_later())
    assert is_one_short_line(bot_copy("en").m27_list_later())

  def test_send_a_question_back_in_the_words_it_was_given(self, copy: SwedishCopy) -> None:
    assert copy.m28_list_question_back(reply="Menar du kontoret på Storgatan?") == "Menar du kontoret på Storgatan?"


class TestM29FileTooLarge:
  def test_names_the_limit_without_asking_for_the_same_file_again(self, locale: BotLocale, copy: SwedishCopy) -> None:
    message = copy.m29_file_too_large(max_mb=10)
    assert matches("för stor" if locale == "sv" else "too large", message)
    assert matches(r"\b10 MB\b", message)
    assert not matches("försök igen" if locale == "sv" else "try again", message)
    assert not DASH.search(message)

  def test_has_its_own_message_id(self) -> None:
    assert Template.M29_FILE_TOO_LARGE == "m29_file_too_large"


class TestM30ListSettled:
  @pytest.fixture
  def sentence(self, locale: BotLocale) -> str:
    return "Den här frågan är löst, du behöver inte svara." if locale == "sv" else "This question is settled, you do not need to answer."

  def test_has_its_own_message_id(self) -> None:
    assert Template.M30_LIST_SETTLED == "m30_list_settled"

  def test_says_the_question_is_settled_and_that_no_answer_is_needed(self, copy: SwedishCopy, sentence: str) -> None:
    assert copy.m30_list_settled() == sentence
    assert copy.m30_list_settled(note=None) == sentence
    assert copy.m30_list_settled(note="") == sentence
    assert is_one_short_line(sentence)

  def test_puts_the_note_of_the_close_on_a_line_of_its_own(self, copy: SwedishCopy, sentence: str) -> None:
    assert copy.m30_list_settled(note="Betalningen är bokförd mot fakturan.") == f"{sentence}\nBetalningen är bokförd mot fakturan."


class TestM31ListPrepared:
  def test_has_its_own_message_id(self) -> None:
    assert Template.M31_LIST_PREPARED == "m31_list_prepared"

  def test_says_the_bookkeeping_waits_for_approval_then_the_address(self, locale: BotLocale, copy: SwedishCopy) -> None:
    sentence = (
      "Jag har förberett bokföringen efter ditt svar. Den väntar på ditt godkännande i appen:"
      if locale == "sv"
      else "I have prepared the bookkeeping from your answer. It is waiting for your approval in the app:"
    )
    url = "https://app.example.test/pending"
    assert copy.m31_list_prepared(url=url) == f"{sentence}\n{url}"
    assert not DASH.search(sentence)
