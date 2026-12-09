"""Accounted's src/lib/auth/__tests__/oauth-partner-clients.test.ts against api.auth.oauth_partner_clients.

The TS read the table through a recorded query chain; here the rows are real oauth_partner_clients rows, and the cases
that asserted the chain's filters assert what the filters do (another host, a revoked row, the newest name).
"""

from typing import Any

import pytest
from api.auth.oauth_partner_clients import (
  PartnerClient,
  find_partner_client,
  partner_client_names,
  partner_client_value,
  partner_row_matches,
  partner_slug_of,
  redirect_uri_host,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

EXACT = {"host": "partner.example.com", "path": "/oauth/callback", "match": "exact"}
PREFIX = {"host": "gateway.example.com", "path": "/upstream", "match": "prefix"}


class TestPartnerRowMatches:
  @pytest.mark.parametrize(
    ("uri", "expected"),
    [
      ("https://partner.example.com/oauth/callback", True),
      ("https://partner.example.com/oauth/callback/", False),
      ("https://partner.example.com/oauth/callback?next=x", False),
      ("https://partner.example.com/oauth/callback#x", False),
      ("https://partner.example.com/oauth/callback/extra", False),
      ("https://partner.example.com/oauth/other", False),
      ("https://www.partner.example.com/oauth/callback", False),
      ("https://partner.example.com:8443/oauth/callback", False),
      ("https://partner.example.com.evil.com/oauth/callback", False),
      ("http://partner.example.com/oauth/callback", False),
    ],
  )
  def test_exact_row(self, uri: str, expected: bool) -> None:
    assert partner_row_matches(uri, **EXACT) is expected

  @pytest.mark.parametrize(
    ("uri", "expected"),
    [
      ("https://gateway.example.com/upstream/a/callback", True),
      ("https://gateway.example.com/upstream/qhx4a3nq/user/2x3vdl/callback", True),
      ("https://gateway.example.com/upstream/callback/", True),
      ("https://gateway.example.com/upstream/v1.2/cb_x-y", True),
      ("https://gateway.example.com/upstream", False),
      ("https://gateway.example.com/upstream/", False),
      ("https://gateway.example.com/upstream/../evil", False),
      ("https://gateway.example.com/upstream/a/../../evil", False),
      ("https://gateway.example.com/upstream/./a", False),
      ("https://gateway.example.com/upstream/%2e%2e/evil", False),
      ("https://gateway.example.com/upstream/a?next=https://evil.com", False),
      ("https://gateway.example.com/upstream/a#x", False),
      ("https://gateway.example.com/upstream//evil.com", False),
      ("https://gateway.example.com/upstream/a\\evil", False),
      ("https://gateway.example.com/upstreamx/a", False),
      ("https://app.gateway.example.com/upstream/a", False),
      ("https://gateway.example.com@evil.com/upstream/a", False),
      # Python's `$` also matches before a final newline; the port must not.
      ("https://gateway.example.com/upstream/a\n", False),
    ],
  )
  def test_prefix_row(self, uri: str, expected: bool) -> None:
    assert partner_row_matches(uri, **PREFIX) is expected

  def test_treats_a_prefix_written_with_a_trailing_slash_like_one_without(self) -> None:
    row = {**PREFIX, "path": "/upstream/"}
    assert partner_row_matches("https://gateway.example.com/upstream/a", **row) is True
    assert partner_row_matches("https://gateway.example.com/upstream/", **row) is False

  def test_matches_an_exact_root_path_only_as_written(self) -> None:
    root = {"host": "ext.example.org", "path": "/", "match": "exact"}
    assert partner_row_matches("https://ext.example.org/", **root) is True
    assert partner_row_matches("https://ext.example.org", **root) is False
    assert partner_row_matches("https://ext.example.org/a", **root) is False

  def test_matches_nothing_for_a_row_the_table_constraints_should_have_refused(self) -> None:
    assert partner_row_matches("https://gateway.example.com/a", **{**PREFIX, "path": "/"}) is False
    assert partner_row_matches("https://Gateway.example.com/upstream/a", **{**PREFIX, "host": "Gateway.example.com"}) is False
    assert partner_row_matches("https://10.0.0.1/upstream/a", **{**PREFIX, "host": "10.0.0.1"}) is False
    assert partner_row_matches("https://gateway.example.com/../a", host="gateway.example.com", path="/../a", match="exact") is False
    assert partner_row_matches("https://gateway.example.com/a?x", host="gateway.example.com", path="/a?x", match="exact") is False
    assert partner_row_matches("https://gateway.example.com/upstream/a", **{**PREFIX, "match": "regex"}) is False


class TestRedirectUriHost:
  @pytest.mark.parametrize(
    ("uri", "expected"),
    [
      ("https://partner.example.com/cb", "partner.example.com"),
      ("https://partner.example.com", "partner.example.com"),
      ("https://partner.example.com:443/cb", None),
      ("https://user@partner.example.com/cb", None),
      ("https://Partner.example.com/cb", None),
      ("http://partner.example.com/cb", None),
      ("cursor://anysphere.cursor-mcp/oauth/callback", None),
      ("https://partner.example.com?x=1", None),
    ],
  )
  def test_host(self, uri: str, expected: str | None) -> None:
    assert redirect_uri_host(uri) == expected


class TestPartnerClientValues:
  def test_round_trips_a_slug_through_api_keys_client(self) -> None:
    assert partner_client_value("acme") == "partner:acme"
    assert partner_slug_of("partner:acme") == "acme"

  def test_reads_no_slug_from_other_clients_or_malformed_values(self) -> None:
    for value in ["claude", "registered:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "partner:", "partner:Acme", "partner:a", "partner:acme x", None]:
      assert partner_slug_of(value) is None


ROWS: list[dict[str, Any]] = [
  {"slug": "gateway", "name": "Gateway", "host": "gateway.example.com", "path": "/upstream", "match": "prefix", "at": "2026-11-19T10:00:00Z", "revoked": None},
  {
    "slug": "gateway_special",
    "name": "Gateway Special",
    "host": "gateway.example.com",
    "path": "/upstream/special/callback",
    "match": "exact",
    "at": "2026-11-19T11:00:00Z",
    "revoked": None,
  },
  {
    "slug": "gateway_deep",
    "name": "Gateway Deep",
    "host": "gateway.example.com",
    "path": "/upstream/deep",
    "match": "prefix",
    "at": "2026-11-19T12:00:00Z",
    "revoked": None,
  },
  {
    "slug": "old",
    "name": "Old Partner",
    "host": "old.example.com",
    "path": "/cb",
    "match": "exact",
    "at": "2026-01-01T00:00:00Z",
    "revoked": "2026-06-01T00:00:00Z",
  },
  {
    "slug": "old",
    "name": "Old Partner AB",
    "host": "old2.example.com",
    "path": "/cb",
    "match": "exact",
    "at": "2026-02-01T00:00:00Z",
    "revoked": "2026-06-01T00:00:00Z",
  },
]


async def _insert_rows(session: AsyncSession) -> dict[str, str]:
  ids: dict[str, str] = {}
  for row in ROWS:
    ids[f"{row['slug']}@{row['host']}"] = str(
      (
        await session.execute(
          text("""
            INSERT INTO oauth_partner_clients (slug, name, host, path, match, note, created_at, revoked_at)
            VALUES (:slug, :name, :host, :path, :match, 'checked by the test',
                    CAST(CAST(:at AS text) AS timestamptz), CAST(CAST(:revoked AS text) AS timestamptz))
            RETURNING id
          """),
          row,
        )
      ).scalar_one()
    )
  return ids


@pytest.mark.asyncio
class TestFindPartnerClient:
  async def test_reads_only_the_active_rows_of_the_uri_host_and_returns_the_matching_partner(self, session: AsyncSession) -> None:
    ids = await _insert_rows(session)
    found = await find_partner_client(session, "https://gateway.example.com/upstream/a/callback")
    assert found == PartnerClient(id=ids["gateway@gateway.example.com"], slug="gateway", name="Gateway")

  async def test_prefers_an_exact_row_then_the_longer_prefix(self, session: AsyncSession) -> None:
    await _insert_rows(session)
    special = await find_partner_client(session, "https://gateway.example.com/upstream/special/callback")
    deep = await find_partner_client(session, "https://gateway.example.com/upstream/deep/x")
    assert (special and special.slug, deep and deep.slug) == ("gateway_special", "gateway_deep")

  async def test_finds_nothing_for_a_revoked_row_another_host_or_a_uri_no_row_covers(self, session: AsyncSession) -> None:
    await _insert_rows(session)
    assert await find_partner_client(session, "https://old.example.com/cb") is None
    assert await find_partner_client(session, "https://gateway.example.com/other") is None
    assert await find_partner_client(session, "https://unknown.example.com/upstream/a") is None
    assert await find_partner_client(session, "https://gateway.example.com:443/upstream/a") is None
    assert await find_partner_client(session, "http://gateway.example.com/upstream/a") is None

  async def test_raises_when_the_table_cannot_be_read_so_the_caller_decides(self, session: AsyncSession) -> None:
    class Broken:
      async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("db down")

    with pytest.raises(RuntimeError):
      await find_partner_client(Broken(), "https://gateway.example.com/upstream/a")  # type: ignore[arg-type]


@pytest.mark.asyncio
class TestPartnerClientNames:
  async def test_names_each_slug_by_its_newest_row_revoked_rows_included(self, session: AsyncSession) -> None:
    await _insert_rows(session)
    names = await partner_client_names(session, ["old", "gateway", "old", "missing"])
    assert names == {"old": "Old Partner AB", "gateway": "Gateway"}

  async def test_reads_nothing_for_no_slugs_and_answers_empty_on_a_failed_read(self, session: AsyncSession) -> None:
    class Unreadable:
      def begin_nested(self) -> Any:
        raise RuntimeError("db down")

    class NeverRead:
      def begin_nested(self) -> Any:
        raise AssertionError("read")

    assert await partner_client_names(NeverRead(), []) == {}  # type: ignore[arg-type]
    assert await partner_client_names(Unreadable(), ["gateway"]) == {}  # type: ignore[arg-type]
