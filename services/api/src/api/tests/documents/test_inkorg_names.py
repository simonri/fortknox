"""The server half of src/lib/inkorg/__tests__/names.test.ts (documents.api.07): readable_name, which portal_service
names a portal by. The test file also runs verbatim against the web copy (apps/web/src/lib/inkorg/names.test.ts)."""

import pytest
from api.documents.inkorg_names import readable_name


class TestReadableName:
  def test_sets_a_banks_capitals_in_title_case(self) -> None:
    assert readable_name("MOLNTJANSTEN") == "Molntjansten"
    assert readable_name("KAFE SOLROS") == "Kafe Solros"
    assert readable_name("NORD-OST BYGG") == "Nord-Ost Bygg"
    assert readable_name("KVARNBY JÄRN & FÄRG") == "Kvarnby Järn & Färg"

  def test_keeps_company_forms_short_words_and_words_with_digits_as_written(self) -> None:
    assert readable_name("TELIA SVERIGE AB") == "Telia Sverige AB"
    assert readable_name("HETZNER ONLINE GMBH") == "Hetzner Online GmbH"
    assert readable_name("CIRCLE K 4471") == "Circle K 4471"
    assert readable_name("OKQ8 SOLNA") == "OKQ8 Solna"
    assert readable_name("SJ AB") == "SJ AB"
    assert readable_name("KJELL & CO 1043") == "Kjell & Co 1043"

  @pytest.mark.needs_stub("api.parties.vendor_marks.vendor_look")
  def test_keeps_a_known_vendors_own_spelling(self) -> None:
    assert readable_name("IKEA KUNGENS KURVA") == "IKEA Kungens Kurva"
    assert readable_name("PAYPAL *SPOTIFY") == "PayPal *Spotify"
    assert readable_name("OPENAI *CHATGPT SUBSCR") == "OpenAI *Chatgpt Subscr"

  def test_leaves_punctuation_where_it_stands(self) -> None:
    assert readable_name("BYGGHANDELN (SVERIGE) AB,") == "Bygghandeln (Sverige) AB,"

  def test_leaves_a_name_someone_already_cased_and_nothing_at_all_alone(self) -> None:
    assert readable_name("Kjell & Company") == "Kjell & Company"
    assert readable_name("iZettle") == "iZettle"
    assert readable_name("Telia SVERIGE") == "Telia SVERIGE"
    assert readable_name("1250") == "1250"
    assert readable_name("") == ""
    assert readable_name(None) is None
