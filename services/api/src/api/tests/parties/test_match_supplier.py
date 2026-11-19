"""Port of src/lib/suppliers/__tests__/match-supplier.test.ts (24 cases) against api.suppliers.match on real Postgres.

The TS stubbed the suppliers table per query shape and asserted on the recorded filters. Here the register is real
rows in a seeded company, and the query shapes are observed by wrapping the module's two statement helpers (`spy`):
`_scan` (the fetchAllRows scans over org_number / vat_number) and `_first_id` (the maybeSingle lookups: exact
org_number and name). A scan error is the wrapped `_scan` raising, as fetchAllRows threw on `{ error }`.

Three cases beyond the TS file pin the parties.api.03 fix round: `_str`'s blank check uses JS trim's whitespace, and
the matchers take both `supplier_identity_from`'s output and the camelCase extraction blob, as Accounted's callers do.
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.suppliers import match as match_module
from api.suppliers.match import (
  SupplierIdentity,
  SupplierMatch,
  escape_like_pattern,
  match_supplier_by_identity,
  match_supplier_id,
  supplier_identity_from,
  vat_number_key,
  vat_numbers_match,
)
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.parties.conftest import insert_supplier
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


class Spy:
  def __init__(self) -> None:
    self.scans: list[tuple[str, bool]] = []
    self.lookups: list[tuple[str, str]] = []
    self.fail_scan: set[str] = set()

  @property
  def scanned(self) -> list[str]:
    return [column for column, _ in self.scans]

  @property
  def name_lookups(self) -> list[str]:
    return [value for where, value in self.lookups if where.startswith("name")]


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Spy:
  recorder = Spy()
  real_scan = match_module._scan
  real_first_id = match_module._first_id

  async def scan(session: AsyncSession, company_id: str, column: str, *, live_only: bool) -> list[dict[str, Any]]:
    recorder.scans.append((column, live_only))
    if column in recorder.fail_scan:
      raise DBAPIError("SELECT", {}, Exception("connection reset"))
    return await real_scan(session, company_id, column, live_only=live_only)

  async def first_id(session: AsyncSession, company_id: str, where: str, value: str) -> str | None:
    recorder.lookups.append((where, value))
    return await real_first_id(session, company_id, where, value)

  monkeypatch.setattr(match_module, "_scan", scan)
  monkeypatch.setattr(match_module, "_first_id", first_id)
  return recorder


async def supplier(session: AsyncSession, seeded: Seeded, **values: Any) -> str:
  return str(await insert_supplier(session, seeded.company_id, seeded.user_id, **values))


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


# --- vatNumberKey ---


def test_vat_number_key_strips_formatting_and_uppercases() -> None:
  assert vat_number_key("se 556012-5790 01") == "SE556012579001"
  assert vat_number_key("IE6364992H") == "IE6364992H"


def test_vat_number_key_rejects_values_too_short_to_identify_anything() -> None:
  for value in ("SE", "-", "", None):
    assert vat_number_key(value) is None


# --- vatNumbersMatch ---


def test_vat_numbers_match_across_formatting_variants() -> None:
  assert vat_numbers_match("IE 6364992 H", "ie6364992h") is True


def test_vat_numbers_match_when_only_one_side_carries_the_country_prefix() -> None:
  assert vat_numbers_match("SE556012579001", "556012579001") is True
  assert vat_numbers_match("556012579001", "SE556012579001") is True


def test_vat_numbers_match_keeps_different_countries_distinct() -> None:
  assert vat_numbers_match("IE6364992H", "SE6364992H") is False


def test_vat_numbers_match_never_matches_on_a_missing_value() -> None:
  assert vat_numbers_match(None, "IE6364992H") is False
  assert vat_numbers_match("IE6364992H", None) is False
  assert vat_numbers_match(None, None) is False


# --- supplierIdentityFrom ---


def test_supplier_identity_from_reads_the_extraction_schema_shape() -> None:
  assert supplier_identity_from({"name": "Adobe Systems Software Ireland Ltd", "orgNumber": None, "vatNumber": "IE6364992H"}) == SupplierIdentity(
    name="Adobe Systems Software Ireland Ltd", org_number=None, vat_number="IE6364992H"
  )


def test_supplier_identity_from_accepts_the_legacy_organization_number_spelling() -> None:
  assert supplier_identity_from({"organizationNumber": "5566778899"}).org_number == "5566778899"


def test_supplier_identity_from_treats_blank_strings_and_non_strings_as_absent() -> None:
  assert supplier_identity_from({"name": "  ", "vatNumber": 42}) == SupplierIdentity()
  assert supplier_identity_from(None) == SupplierIdentity()


def test_supplier_identity_from_blank_is_js_trim_whitespace() -> None:
  # JS trim() strips U+FEFF (a BOM-only name is blank) and keeps U+001C-U+001F and U+0085, unlike str.strip().
  assert supplier_identity_from({"name": "\ufeff"}).name is None
  assert supplier_identity_from({"name": " \u3000\ufeff\u00a0"}).name is None
  assert supplier_identity_from({"name": "\x1c"}).name == "\x1c"
  assert supplier_identity_from({"name": "\x85"}).name == "\x85"


# --- matchSupplierByIdentity ---


@pytest.mark.asyncio
async def test_prefers_org_number_over_everything_else(session: AsyncSession, seeded: Seeded) -> None:
  by_org = await supplier(session, seeded, name="Org Holder AB", org_number="5566778899")
  await supplier(session, seeded, name="Vat Holder AB", vat_number="SE556012579001")
  await supplier(session, seeded, name="Acme AB")
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number="5566778899", vat_number="SE556012579001", name="Acme AB"))
  assert match == SupplierMatch(supplier_id=by_org, matched_on="org_number")


@pytest.mark.asyncio
# #2391: the form stores 556677-8899, the extractor emits 5566778899.
async def test_matches_org_number_across_every_spelling_of_the_same_identity(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  ids = {
    "hyphen": await supplier(session, seeded, name="Hyphen AB", org_number="556677-8899"),
    "other": await supplier(session, seeded, name="Other AB", org_number="5560125790"),
    "twelve": await supplier(session, seeded, name="Twelve", org_number="198001011231"),
  }
  await supplier(session, seeded, name="A brand name that is not the registered one")
  cases = [
    ("5566778899", "hyphen"),
    ("556677-8899", "hyphen"),
    ("165566778899", "hyphen"),
    ("16556677-8899", "hyphen"),
    ("556677 8899", "hyphen"),
    ("800101-1231", "twelve"),
    ("8001011231", "twelve"),
  ]
  for extracted, expected in cases:
    spy.lookups.clear()
    match = await match_supplier_by_identity(
      session, seeded.company_id, SupplierIdentity(org_number=extracted, name="A brand name that is not the registered one")
    )
    assert match == SupplierMatch(supplier_id=ids[expected], matched_on="org_number"), extracted
    assert spy.name_lookups == [], extracted


@pytest.mark.asyncio
async def test_scans_live_suppliers_only(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  # The archived hyphenated row sorts first by id; the live bare row must win.
  archived = await supplier(session, seeded, id=UUID(int=1), name="Old AB", org_number="556677-8899")
  live = await supplier(session, seeded, id=UUID(int=2**128 - 1), name="New AB", org_number="5566778899")
  await session.execute(
    text("UPDATE suppliers SET archived_at = now() WHERE id = :a"),
    {"a": UUID(archived)},
  )
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number="556677-8899"))
  assert match == SupplierMatch(supplier_id=live, matched_on="org_number")
  assert spy.scans == [("org_number", True)]


@pytest.mark.asyncio
async def test_does_not_treat_a_vat_number_or_a_foreign_number_as_a_swedish_org_number(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  # 556677889901 is orgnr + 01; its last 10 digits are somebody else.
  await supplier(session, seeded, name="Wrong AB", org_number="6677889901")
  for value in ("SE556677889901", "556677889901", "BE0123456789"):
    assert await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number=value)) is None, value
  assert "org_number" not in spy.scanned


@pytest.mark.asyncio
async def test_never_matches_junk_in_the_register_against_a_real_org_number(session: AsyncSession, seeded: Seeded) -> None:
  await supplier(session, seeded, name="Junk", org_number="12345")
  await supplier(session, seeded, name="Foreign", org_number="DK12345678")
  assert await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number="5566778899")) is None


@pytest.mark.asyncio
async def test_falls_back_to_an_exact_lookup_for_a_value_that_is_not_a_swedish_org_number(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  foreign = await supplier(session, seeded, name="Foreign ApS", org_number="DK12345678")
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number="DK12345678"))
  assert match == SupplierMatch(supplier_id=foreign, matched_on="org_number")
  assert ("org_number = :v", "DK12345678") in spy.lookups
  assert "org_number" not in spy.scanned


@pytest.mark.asyncio
async def test_falls_through_to_vat_number_and_name_when_the_org_number_scan_fails(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  spy.fail_scan.add("org_number")
  await supplier(session, seeded, name="Org Holder AB", org_number="5566778899")
  by_vat = await supplier(session, seeded, name="Vat Holder AB", vat_number="SE556677889901")
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number="5566778899", vat_number="SE556677889901"))
  assert match == SupplierMatch(supplier_id=by_vat, matched_on="vat_number")


@pytest.mark.asyncio
async def test_falls_back_to_vat_number_when_there_is_no_org_number_the_adobe_case(session: AsyncSession, seeded: Seeded) -> None:
  await supplier(session, seeded, name="Other GmbH", vat_number="DE123456789")
  adobe = await supplier(session, seeded, name="Adobe Ireland", vat_number="IE6364992H")
  match = await match_supplier_by_identity(
    session, seeded.company_id, SupplierIdentity(org_number=None, vat_number="IE6364992H", name="Adobe Systems Software Ireland Ltd")
  )
  assert match == SupplierMatch(supplier_id=adobe, matched_on="vat_number")


@pytest.mark.asyncio
async def test_falls_through_to_name_when_no_identifier_matches(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  await supplier(session, seeded, name="Other GmbH", vat_number="DE123456789")
  by_name = await supplier(session, seeded, name="ADOBE SYSTEMS SOFTWARE IRELAND LTD")
  match = await match_supplier_by_identity(
    session, seeded.company_id, SupplierIdentity(org_number=None, vat_number="IE6364992H", name="Adobe Systems Software Ireland Ltd")
  )
  assert match == SupplierMatch(supplier_id=by_name, matched_on="name")
  assert spy.name_lookups == ["Adobe Systems Software Ireland Ltd"]


@pytest.mark.asyncio
async def test_escapes_like_metacharacters_in_the_name_lookup(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  assert escape_like_pattern("100 % Solutions_AB") == "100 \\% Solutions\\_AB"
  # A wildcard reading of the pattern would match this row; the escaped one must not.
  await supplier(session, seeded, name="100 Percent Solutions-AB")
  assert await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(name="100 % Solutions_AB")) is None
  assert spy.name_lookups == ["100 \\% Solutions\\_AB"]
  literal = await supplier(session, seeded, name="100 % solutions_ab")
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(name="100 % Solutions_AB"))
  assert match == SupplierMatch(supplier_id=literal, matched_on="name")


@pytest.mark.asyncio
async def test_returns_null_when_nothing_matches(session: AsyncSession, seeded: Seeded) -> None:
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number=None, vat_number="IE6364992H", name="Unknown Ltd"))
  assert match is None


@pytest.mark.asyncio
async def test_skips_lookups_entirely_for_an_empty_identity(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(org_number=None, vat_number=None, name=None))
  assert match is None
  assert spy.scans == []
  assert spy.lookups == []


@pytest.mark.asyncio
async def test_falls_through_to_name_when_the_vat_number_scan_fails(session: AsyncSession, seeded: Seeded, spy: Spy) -> None:
  spy.fail_scan.add("vat_number")
  await supplier(session, seeded, name="Adobe Ireland", vat_number="IE6364992H")
  by_name = await supplier(session, seeded, name="Adobe Systems Software Ireland Ltd")
  match = await match_supplier_by_identity(session, seeded.company_id, SupplierIdentity(vat_number="IE6364992H", name="Adobe Systems Software Ireland Ltd"))
  assert match == SupplierMatch(supplier_id=by_name, matched_on="name")


# --- matchSupplierId ---


@pytest.mark.asyncio
async def test_match_supplier_id_returns_just_the_id(session: AsyncSession, seeded: Seeded) -> None:
  by_org = await supplier(session, seeded, name="Org Holder AB", org_number="556677-8899")
  assert await match_supplier_id(session, seeded.company_id, SupplierIdentity(org_number="5566778899")) == by_org


@pytest.mark.asyncio
async def test_match_supplier_id_returns_null_when_unmatched(session: AsyncSession, seeded: Seeded) -> None:
  assert await match_supplier_id(session, seeded.company_id, SupplierIdentity(name="Nope")) is None


# --- composition: supplierIdentityFrom -> matchSupplierId, and the camelCase blob passed straight in ---


@pytest.mark.asyncio
async def test_match_supplier_id_takes_supplier_identity_from_output(session: AsyncSession, seeded: Seeded) -> None:
  # receipt-hunt/ingest.ts and credit-target.ts: matchSupplierId(supabase, companyId, supplierIdentityFrom(extracted.supplier)).
  by_org = await supplier(session, seeded, name="Org Holder AB", org_number="556677-8899")
  by_vat = await supplier(session, seeded, name="Adobe Systems Software Ireland Ltd", vat_number="IE6364992H")
  assert await match_supplier_id(session, seeded.company_id, supplier_identity_from({"orgNumber": "5566778899"})) == by_org
  assert await match_supplier_id(session, seeded.company_id, supplier_identity_from({"organizationNumber": "556677-8899"})) == by_org
  assert await match_supplier_id(session, seeded.company_id, supplier_identity_from({"orgNumber": None, "vatNumber": "ie 6364992h"})) == by_vat
  assert await match_supplier_id(session, seeded.company_id, supplier_identity_from({"name": "\ufeff"})) is None
  assert await match_supplier_id(session, seeded.company_id, supplier_identity_from(None)) is None


@pytest.mark.asyncio
async def test_match_supplier_by_identity_takes_the_camel_case_extraction_blob(session: AsyncSession, seeded: Seeded) -> None:
  # upload-and-extract.ts and the MCP server pass extracted.supplier (camelCase, extra keys) straight to the matcher.
  by_org = await supplier(session, seeded, name="Org Holder AB", org_number="556677-8899")
  by_name = await supplier(session, seeded, name="Named Supplier AB")
  blob = {"orgNumber": "5566778899", "vatNumber": None, "name": "Something Else", "address": "Gatan 1"}
  assert await match_supplier_by_identity(session, seeded.company_id, blob) == SupplierMatch(supplier_id=by_org, matched_on="org_number")
  assert await match_supplier_id(session, seeded.company_id, {"name": "named supplier ab"}) == by_name
  assert await match_supplier_id(session, seeded.company_id, {"orgNumber": 5566778899, "name": None}) is None
