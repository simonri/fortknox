"""Port of src/lib/worklist/__tests__/missing-underlag.test.ts: the errand is derived from the ledger by the classifier the agent's
sentence per verifikat uses. TestTheRead is the read behind it, on real rows."""

from typing import Any

import pytest
from api.agent.worklist import missing_underlag
from api.agent.worklist.missing_underlag import MISSING_UNDERLAG_SAMPLE, list_missing_underlag_sample, summarise_missing_underlag
from api.tests.agent.worklist_world import Work
from api.tests.fixtures.pg import as_user, insert_user

ELLEVIO: Any = {"id": "p-ellevio", "counterparty_key": "ellevio", "vendor_name": "Ellevio", "url": "https://www.ellevio.se/foretag"}
NOTHING = {"total": 0, "sampled": 0, "top": None}


def described(*descriptions: str | None) -> list[dict[str, Any]]:
  return [{"description": description} for description in descriptions]


class TestSummary:
  @pytest.mark.parametrize(
    ("descriptions", "top"),
    [
      (["ICA Kvantum Solna", "Coop Stadshagen", "Hetzner Online GmbH"], {"kind": "kivra", "count": 2}),
      (["Hetzner Online GmbH", "EasyPark", "Circle K Bromma"], {"kind": "paper", "count": 2}),
      (["Lön augusti", "Skatteverket skattekonto"], {"kind": "not_mail", "count": 2}),
      # The compound words of can_have_email_receipt come with it.
      (["Löneutbetalning augusti"], {"kind": "not_mail", "count": 1}),
      # A tie goes to the larger amount, which the read returns first.
      (["ICA Maxi", "EasyPark"], {"kind": "kivra", "count": 1}),
      (["EasyPark", "ICA Maxi"], {"kind": "paper", "count": 1}),
    ],
  )
  def test_names_the_most_common_errand(self, descriptions: list[str], top: dict[str, Any]) -> None:
    assert summarise_missing_underlag(12, described(*descriptions)) == {"total": 12, "sampled": len(descriptions), "top": top}

  def test_an_imported_verifikat_is_imported_whatever_its_words(self) -> None:
    rows = [{"description": words, "source_type": "import"} for words in ("ICA Kvantum Solna", "Hetzner Online GmbH", "Lön augusti")]
    summary = summarise_missing_underlag(180, [*rows, {"description": "Coop Stadshagen", "source_type": "bank_transaction"}])
    assert summary["top"] == {"kind": "imported", "count": 3}

  def test_a_supplier_the_company_pointed_at_its_portal_is_a_portal_errand(self) -> None:
    rows = described("ELLEVIO AB AUTOGIRO", "ELLEVIO AB AUTOGIRO", "ICA Maxi")
    assert summarise_missing_underlag(3, rows)["top"] == {"kind": "mail", "count": 2}
    assert summarise_missing_underlag(3, rows, [ELLEVIO])["top"] == {"kind": "portal", "count": 2}

  def test_has_nothing_to_say_without_rows(self) -> None:
    assert summarise_missing_underlag(0, []) == NOTHING
    assert summarise_missing_underlag(0, described("ICA Maxi")) == NOTHING
    assert summarise_missing_underlag(9, []) == {"total": 9, "sampled": 0, "top": None}

  def test_survives_a_row_without_a_description(self) -> None:
    assert summarise_missing_underlag(1, described(None)) == {"total": 1, "sampled": 1, "top": {"kind": "mail", "count": 1}}


@pytest.mark.asyncio
class TestTheRead:
  @pytest.fixture
  def errors(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(missing_underlag.log, "error", lambda _message, fields: logged.append(fields))
    return logged

  async def bought(self, work: Work, description: str, times: int = 1, **columns: Any) -> None:
    for _ in range(times):
      await work.verifikat("2026-05-01", ("5410", 100, 0), ("1930", 0, 100), description=description, **columns)

  async def test_classifies_one_page_with_the_companys_portals_and_counts_them_all(self, work: Work, errors: list[dict[str, Any]]) -> None:
    await self.bought(work, "ELLEVIO AB AUTOGIRO", MISSING_UNDERLAG_SAMPLE + 1)
    page = {"total": MISSING_UNDERLAG_SAMPLE + 1, "sampled": MISSING_UNDERLAG_SAMPLE}
    assert await list_missing_underlag_sample(work.session, work.company_id) == {**page, "top": {"kind": "mail", "count": MISSING_UNDERLAG_SAMPLE}}
    await work.insert("company_portals", **{key: ELLEVIO[key] for key in ("counterparty_key", "vendor_name", "url")})
    portal = {**page, "top": {"kind": "portal", "count": MISSING_UNDERLAG_SAMPLE}}
    assert await list_missing_underlag_sample(work.session, work.company_id) == portal
    # Portals that cannot be read leave the words to say it.
    async with work.unreadable("FROM company_portals"):
      assert await list_missing_underlag_sample(work.session, work.company_id) == {**page, "top": {"kind": "mail", "count": MISSING_UNDERLAG_SAMPLE}}
    assert errors == []

  async def test_reads_the_source_type(self, work: Work) -> None:
    await self.bought(work, "ICA Maxi", source_type="import")
    assert (await list_missing_underlag_sample(work.session, work.company_id))["top"] == {"kind": "imported", "count": 1}

  async def test_a_refused_or_failed_read_is_nothing_and_logged(self, work: Work, errors: list[dict[str, Any]]) -> None:
    await self.bought(work, "ICA Maxi")
    async with as_user(work.session, await insert_user(work.session)):
      assert await list_missing_underlag_sample(work.session, work.company_id) == NOTHING
    async with work.unreadable("journal_entry_no_doc_required"):
      assert await list_missing_underlag_sample(work.session, work.company_id) == NOTHING
    company_id = str(work.company_id)
    assert errors == [{"companyId": company_id, "reason": "VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN"}, {"companyId": company_id, "reason": "boom"}]
    assert (await list_missing_underlag_sample(work.session, work.company_id))["total"] == 1
