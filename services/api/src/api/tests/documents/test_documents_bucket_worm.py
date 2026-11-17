"""Port of tests/pg/documents-bucket-worm.pg.test.ts: no client-side DELETE of a documents-bucket object.

Accounted's bucket was Supabase Storage, reachable from the browser under storage.objects RLS; production carried a
hand-made `users_delete_own_documents` policy that let an uploader destroy the bytes of underlag linked to a posted
verifikat (BFL 7 kap 2 § retention). Fortknox's objects live in S3 (PLAN 4.6) and no client holds storage
credentials: the only client-reachable storage surface is the API's /storage proxy, which forwards signed GET, HEAD
and PUT requests and nothing else. So the WORM guarantee is asserted on that surface: no route under /storage
deletes or rewrites an object, and a DELETE of the legacy-layout or company-scoped key the TS used is refused before
anything reaches storage.

Not here: the three ratchet probes ("sees a FOR ALL policy", "sees a bucketless policy", "a policy scoped to another
bucket is not flagged"). They test the pg_policy catalogue scan over storage.objects, which does not exist without
Supabase Storage (PLAN 4.1 step 4).
"""

from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.asyncio

DESTRUCTIVE = {"DELETE", "PATCH", "POST"}


async def test_no_client_reachable_delete_update_or_post_route_covers_the_documents_bucket(client: httpx.AsyncClient) -> None:
  """Every method that could destroy or rewrite an object is refused under /storage, whatever the path (a bucketless
  route is the shape that covers documents by omission); the allowed methods are the signed read and upload."""
  key = f"documents/{uuid4()}/{uuid4()}/1700000000101_kvitto.pdf"
  for path in (f"/storage/sign/{key}?token=t", f"/storage/upload/sign/{key}?token=t", f"/storage/{key}", "/storage/anything"):
    for method in sorted(DESTRUCTIVE):
      res = await client.request(method, path)
      assert res.status_code == 405, (method, path)
      assert set(res.headers["allow"].replace(" ", "").split(",")) <= {"GET", "HEAD", "PUT", "OPTIONS"}


@pytest.mark.parametrize("layout", ["legacy", "company-scoped"])
async def test_the_uploader_cannot_delete_their_own_object(client: httpx.AsyncClient, layout: str) -> None:
  owner, company = uuid4(), uuid4()
  key = f"documents/{owner}/1700000000100_kvitto.pdf" if layout == "legacy" else f"documents/{company}/{owner}/1700000000101_kvitto.pdf"
  for path in (f"/storage/sign/{key}?token=t", f"/storage/upload/sign/{key}?token=t", f"/storage/{key}"):
    res = await client.delete(path)
    assert res.status_code == 405, path
