"""Port of src/lib/receipt-hunt/__tests__/portal-directory.test.ts (12): the directory turns a bank descriptor into a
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

  def test_never_sends_a_cloud_bill_to_workspace(self) -> None:
    assert _vendor("GOOGLE CLOUD 6ZZS77") != "Google Workspace"
    assert _vendor("GOOGLE WORKSPACE REDOV") == "Google Workspace"

  def test_knows_the_swedish_and_ads_vendors_whose_invoice_waits_behind_a_login(self) -> None:
    # Bank texts as they read on production rows, 2026-10-20.
    assert _vendor("GOOGLE *ADS8555") == "Google Ads"
    assert _vendor("Kortköp 251226 CLOUDFLARE") == "Cloudflare"
    assert _vendor("AMAZON PRIME") == "Amazon"
    assert _vendor("AMZN Mktp FR NF0L50L24") == "Amazon"
    assert _vendor("HALLON") == "Hallon"
    assert _vendor("3 HI3G ACCESS AB") == "Tre"
    assert _vendor("TELENOR SVERIGE AB") == "Telenor"
    assert _vendor("TELIA SVERIGE AB") == "Telia"
    assert _vendor("TELE2 SV AB FÖRETAG ATTN") == "Tele2"

  def test_keeps_an_aws_bill_on_aws_not_on_amazon(self) -> None:
    assert _vendor("AMAZON WEB SERVICES EMEA SARL") == "Amazon Web Services"

  def test_never_offers_a_portal_for_a_payment_that_has_no_invoice(self) -> None:
    assert lookup_portal("Lön Juli Jakob Överföring via internet") is None
    assert lookup_portal("Inbetalning skat BG 0000050501055") is None
    assert lookup_portal("Skatt lön Juni BG 0000050501055") is None

  def test_says_nothing_about_a_supplier_that_emails_its_invoices(self) -> None:
    assert lookup_portal("ANTHROPIC* CLAUDE SUB SAN FRANCISCO") is None
    assert lookup_portal("Vercel Jul Överföring via internet") is None
    assert lookup_portal("SUPABASE PRO SUBSCRIPTION") is None
    # Google Cloud mails "Payment received" with the amount for every card charge (crm#1783).
    assert lookup_portal("GOOGLE CLOUD 6ZZS77") is None
    assert lookup_portal("GOOGLE*CLOUD QTHJ4S") is None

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
