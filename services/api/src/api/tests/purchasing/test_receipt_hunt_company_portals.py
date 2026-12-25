"""Port of src/lib/receipt-hunt/__tests__/company-portals.test.ts (18 cases): a company's own portals, which purchases
one belongs to, that it outranks the directory, and the link rule that decides what may be stored. Python-only: the read
(company-portals-read.ts has no TS test)."""

from typing import Any
from uuid import UUID

import pytest
from api.expenses.receipt_hunt.company_portals import CompanyPortal, normalize_portal_url, portal_key_for, resolve_portal
from api.expenses.receipt_hunt.company_portals_read import read_company_portals
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TELIA: CompanyPortal = {"id": "portal-telia", "counterparty_key": "telia sverige", "vendor_name": "Telia", "url": "https://minasidor.telia.se/foretag"}
# A supplier the shared directory does not know, so only the company's portal can answer.
ELLEVIO: CompanyPortal = {"id": "portal-ellevio", "counterparty_key": "ellevio", "vendor_name": "Ellevio", "url": "https://www.ellevio.se/foretag"}


def portal_id(portals: list[CompanyPortal], descriptor: str) -> str | None:
  found = resolve_portal(portals, descriptor)
  assert found is not None
  return found["id"]


class TestPortalKeyFor:
  def test_folds_the_same_supplier_on_two_dates_and_its_autogiro_row_to_one_key(self) -> None:
    assert portal_key_for("TELIA SVERIGE AB") == "telia sverige"
    assert portal_key_for("  TELIA SVERIGE AB ") == "telia sverige"
    assert portal_key_for("TELIA SVERIGE AB AUTOGIRO") == "telia sverige"
    assert portal_key_for("ELLEVIO AB AUTOGIRO") == "ellevio"

  def test_leaves_the_card_rails_out_of_the_key(self) -> None:
    assert portal_key_for("HETZNER ONLINE GMBH K3667") == "hetzner online"

  def test_names_nobody_from_a_row_that_only_says_how_the_money_moved(self) -> None:
    for descriptor in ("Swish betalning", "SWISH BETALNING 1234567890", "Kortbetalning"):
      assert portal_key_for(descriptor) is None
    # A supplier named next to the rail is still a supplier.
    assert portal_key_for("Swish betalning Frisörsalongen Ek") is not None

  def test_names_nobody_when_the_fold_leaves_too_little(self) -> None:
    for descriptor in (None, "   ", "AB", "12345678"):
      assert portal_key_for(descriptor) is None


class TestResolvePortal:
  def test_answers_the_company_portal_for_every_purchase_from_that_supplier(self) -> None:
    for descriptor in ("TELIA SVERIGE AB", "TELIA SVERIGE AB AUTOGIRO", "Telia Sverige AB faktura 88213344"):
      assert resolve_portal([TELIA], descriptor) == {"vendor": "Telia", "url": "https://minasidor.telia.se/foretag", "note": None, "id": "portal-telia"}

  def test_matches_whole_words_only(self) -> None:
    assert resolve_portal([ELLEVIO], "ELLEVIOAB AUTOGIRO") is None
    assert resolve_portal([{**ELLEVIO, "counterparty_key": "ell"}], "ELLEVIO AB AUTOGIRO") is None

  def test_falls_back_to_the_directory_with_no_id_when_the_company_has_none(self) -> None:
    assert resolve_portal([TELIA], "HETZNER ONLINE GMBH K3667") == {
      "vendor": "Hetzner",
      "url": "https://accounts.hetzner.com/invoice",
      "note": None,
      "id": None,
    }
    assert resolve_portal([], "ELLEVIO AB AUTOGIRO") is None

  def test_puts_the_company_portal_before_the_directory(self) -> None:
    own: CompanyPortal = {"id": "p-h", "counterparty_key": "hetzner online", "vendor_name": "Hetzner", "url": "https://accounts.hetzner.com/invoice/list"}
    assert portal_id([own], "HETZNER ONLINE GMBH K3667") == "p-h"

  def test_takes_the_longest_key_when_two_company_portals_match(self) -> None:
    broad: CompanyPortal = {"id": "p-broad", "counterparty_key": "telia", "vendor_name": "Telia", "url": "https://telia.se"}
    assert portal_id([broad, TELIA], "TELIA SVERIGE AB") == "portal-telia"
    assert portal_id([TELIA, broad], "TELIA COMPANY") == "p-broad"

  def test_never_gives_salary_or_tax_a_portal_even_a_matching_one(self) -> None:
    lon: CompanyPortal = {"id": "p-lon", "counterparty_key": "lon juli", "vendor_name": "Lön", "url": "https://x.se"}
    assert resolve_portal([lon], "Lön Juli Jakob") is None
    assert resolve_portal([TELIA], "Skatt lön Juni BG 0000050501055") is None
    assert resolve_portal([TELIA], None) is None


def ok(url: str) -> dict[str, Any]:
  return {"ok": True, "url": url}


class TestNormalizePortalUrl:
  def test_adds_https_to_a_link_pasted_without_a_scheme(self) -> None:
    assert normalize_portal_url("minasidor.telia.se/foretag") == ok("https://minasidor.telia.se/foretag")
    assert normalize_portal_url("  ellevio.se  ") == ok("https://ellevio.se")
    assert normalize_portal_url("//ellevio.se/mina-sidor") == ok("https://ellevio.se/mina-sidor")
    assert normalize_portal_url("portal.example.se:8443/fakturor") == ok("https://portal.example.se:8443/fakturor")

  def test_drops_the_query_string_where_sessions_and_one_time_tokens_ride(self) -> None:
    assert normalize_portal_url("minasidor.telia.se/foretag?session=abc") == ok("https://minasidor.telia.se/foretag")
    assert normalize_portal_url("https://x.example.se/a?token=1&b=2#top") == ok("https://x.example.se/a#top")

  def test_keeps_the_path_and_the_fragment_a_hash_routed_portal_needs(self) -> None:
    link = "https://admin.microsoft.com/#/billing/bills-payments/invoices"
    assert normalize_portal_url(link) == ok(link)
    assert normalize_portal_url("HTTPS://Minasidor.Telia.SE/Foretag") == ok("https://minasidor.telia.se/Foretag")

  def test_moves_an_http_link_to_https(self) -> None:
    assert normalize_portal_url("http://minasidor.telia.se/foretag") == ok("https://minasidor.telia.se/foretag")
    assert normalize_portal_url("HTTP://Ellevio.se?x=1") == ok("https://ellevio.se")
    assert normalize_portal_url("http://user:pass@minasidor.telia.se") == {"ok": False}

  def test_refuses_every_other_scheme(self) -> None:
    for bad in (
      "javascript:alert(1)",
      "JavaScript:alert(document.cookie)",
      "data:text/html,<script>alert(1)</script>",
      "ftp://files.example.se",
      "mailto:faktura@telia.se",
      "file:///etc/passwd",
    ):
      assert normalize_portal_url(bad) == {"ok": False}, bad

  def test_refuses_a_user_name_or_password_in_the_link(self) -> None:
    assert normalize_portal_url("https://user:pass@minasidor.telia.se") == {"ok": False}
    assert normalize_portal_url("user@minasidor.telia.se") == {"ok": False}

  @pytest.mark.parametrize(
    "link",
    [
      "https://telia.se@telia.se/",
      "https://telia.se:pw@telia.se/a",
      "https://telia.se.@telia.se",
      "https://telia.se:8443@telia.se:8443/",
      "telia.se@telia.se",
      "https://:pw@telia.se",
    ],
  )
  def test_refuses_a_user_name_that_starts_with_the_links_own_host(self, link: str) -> None:
    assert normalize_portal_url(link) == {"ok": False}

  def test_a_control_character_before_the_query_belongs_to_the_link(self) -> None:
    """new URL() reads the whole text before the query goes, so the character is not trailing."""
    assert normalize_portal_url("https://telia.se\x01?x") == {"ok": False}
    assert normalize_portal_url("https://telia.se/faktura\x01?id=1") == ok("https://telia.se/faktura%01")

  def test_an_empty_user_name_is_no_credential_and_is_left_out(self) -> None:
    assert normalize_portal_url("https://@telia.se/a") == ok("https://telia.se/a")

  def test_refuses_a_host_without_a_dot_whitespace_and_nothing_at_all(self) -> None:
    for bad in ("localhost", "https://localhost:3000", "https://telia.", "minasidor telia.se", "", "   ", None):
      assert normalize_portal_url(bad) == {"ok": False}, bad

  def test_refuses_a_link_longer_than_2048_characters(self) -> None:
    assert normalize_portal_url(f"https://x.example.se/{'a' * 2048}") == {"ok": False}
    longest = f"https://x.example.se/{'a' * (2048 - len('https://x.example.se/'))}"
    assert normalize_portal_url(longest) == ok(longest)


class TestReadCompanyPortals:
  @pytest.mark.asyncio
  async def test_reads_the_companys_own_rows_and_answers_none_when_the_read_fails(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(
      text("INSERT INTO company_portals (company_id, counterparty_key, vendor_name, url) VALUES (:c, 'telia', 'Telia', 'https://telia.se')"), {"c": company}
    )
    (portal,) = await read_company_portals(session, company)
    assert (portal["counterparty_key"], portal["vendor_name"], portal["url"]) == ("telia", "Telia", "https://telia.se")
    assert await read_company_portals(session, "not-a-uuid") == []
