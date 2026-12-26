"""Port of src/lib/reports/__tests__/resolve-user-labels.test.ts: the names the processing history, the bokslutsbilagor, the
systemdokumentation and the rättelse log give a user id. A live profile names the person; a deleted account is named from the names
kept for the company whose entries the person corrected (rattelse_actor_names, BFL 5 kap. 5 §)."""

from uuid import uuid4

import pytest
from api.reports.behandlingshistorik import resolve_user_labels_from_profiles
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio


class TestResolveUserLabelsFromProfiles:
  async def test_labels_live_profiles_by_email_else_full_name(self, books: Books) -> None:
    anna = await books.insert("profiles", email="anna@example.se", full_name="Anna Andersson")
    bo = await books.insert("profiles", email="", full_name="Bo Berg")
    # A name kept for a person whose profile names them is not read.
    await _kept(books, anna, "Någon Annan")
    assert await resolve_user_labels_from_profiles(books.session, [anna, bo], books.company_id) == {anna: "anna@example.se", bo: "Bo Berg"}

  async def test_names_a_deleted_account_from_the_names_kept_for_this_company_only(self, books: Books) -> None:
    anna = await books.insert("profiles", email="anna@example.se", full_name=None)
    cecilia = await books.insert("profiles", email="", full_name=None)
    elsewhere = str(uuid4())
    await _kept(books, cecilia, "Cecilia Carlsson")
    await _kept(books, elsewhere, "David Dahl", company_id=uuid4())
    labels = await resolve_user_labels_from_profiles(books.session, [anna, cecilia, elsewhere], books.company_id)
    assert labels == {anna: "anna@example.se", cecilia: "Cecilia Carlsson"}

  async def test_leaves_an_id_unlabelled_when_neither_lookup_names_it(self, books: Books) -> None:
    unnamed = await books.insert("profiles", email="", full_name=None)
    assert await resolve_user_labels_from_profiles(books.session, [unnamed], books.company_id) == {}


async def _kept(books: Books, user_id: str, full_name: str, **columns: object) -> None:
  await books.insert("rattelse_actor_names", user_id=user_id, full_name=full_name, retention_expires_at="2033-12-31", **columns)
