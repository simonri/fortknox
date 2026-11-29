"""Port of src/lib/receipt-hunt/__tests__/portal-directory.test.ts (10): the directory turns a bank descriptor into a
page where the invoice lives. What must not happen: a portal for a salary run, a vendor guessed from a fragment, or a
cloud bill pointed at the wrong Google page.
"""

from urllib.parse import urlsplit

from api.expenses.receipt_hunt.portal_directory import PORTAL_DIRECTORY, lookup_portal


def _vendor(descriptor: str) -> str | None:
  entry = lookup_portal(descriptor)
  return entry.vendor if entry is not None else None


class TestLookupPortal:
  def test_reads_a_card_descriptor_the_bank_has_mangled(self) -> None:
    assert _vendor("OPENAI  CHATGPT SUBSCR") == "OpenAI"
    assert _vendor("Kortköp 260228 HETZNER ONLINE GMBH") == "Hetzner"

  def test_prefers_the_longer_alias_so_a_cloud_bill_is_not_sent_to_workspace(self) -> None:
    assert _vendor("GOOGLE CLOUD 6ZZS77") == "Google Cloud"
    assert _vendor("GOOGLE WORKSPACE REDOV") == "Google Workspace"

  def test_never_offers_a_portal_for_a_payment_that_has_no_invoice(self) -> None:
    assert lookup_portal("Lön Juli Jakob Överföring via internet") is None
    assert lookup_portal("Inbetalning skat BG 0000050501055") is None
    assert lookup_portal("Skatt lön Juni BG 0000050501055") is None

  def test_says_nothing_about_a_supplier_that_emails_its_invoices(self) -> None:
    assert lookup_portal("ANTHROPIC* CLAUDE SUB SAN FRANCISCO") is None
    assert lookup_portal("Vercel Jul Överföring via internet") is None
    assert lookup_portal("SUPABASE PRO SUBSCRIPTION") is None

  def test_says_nothing_about_a_supplier_it_does_not_know(self) -> None:
    assert lookup_portal("ALVIKS KOETT OCH FISK K3667") is None
    assert lookup_portal("RESTAURANG RIDD K3667 Kortköp/uttag") is None

  def test_handles_an_empty_or_missing_descriptor(self) -> None:
    assert lookup_portal(None) is None
    assert lookup_portal("") is None
    assert lookup_portal("   ") is None


class TestTheDirectoryItself:
  def test_sends_everyone_to_a_real_https_page(self) -> None:
    # `new URL(entry.url)` must not throw: an absolute URL with a host.
    for entry in PORTAL_DIRECTORY:
      parsed = urlsplit(entry.url)
      assert parsed.scheme and parsed.netloc
      assert entry.url.startswith("https://")

  def test_gives_every_entry_something_to_match_on(self) -> None:
    for entry in PORTAL_DIRECTORY:
      assert len(entry.aliases) > 0
      for alias in entry.aliases:
        assert alias == alias.lower()
        assert len(alias) >= 3

  def test_does_not_name_two_vendors_the_same_thing(self) -> None:
    names = [e.vendor for e in PORTAL_DIRECTORY]
    assert len(set(names)) == len(names)

  def test_keeps_aliases_distinct_so_a_lookup_cannot_be_ambiguous(self) -> None:
    seen: dict[str, str] = {}
    for entry in PORTAL_DIRECTORY:
      for alias in entry.aliases:
        assert alias not in seen
        seen[alias] = entry.vendor
