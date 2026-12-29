"""Port of src/app/api/bolaget/__tests__/admin-doors.test.ts (30): the ownership and signatory registers are written by an
owner or admin; a plain member, who passes the write guard, is refused before the handler runs."""

from typing import Any

import httpx
import pytest
from api.corporate import beneficial_owners, people, roles, share_register
from api.corporate import service as corporate
from api.models.user import User
from api.tests.bookkeeping.conftest import answers
from api.tests.corporate.conftest import done
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ID = "22222222-2222-4222-8222-222222222222"
ANNA = "11111111-1111-4111-8111-111111111111"
ASSESSMENT = {
  "assessed_on": "2026-10-29",
  "conclusion": "owners_identified",
  "owners": [{"party_id": ANNA}],
  "family_aggregation_checked": True,
  "control_agreements": False,
}
SHARE_CLASS = {"id": ID, "code": "B", "votes_per_share": 1}

# method, path, body, the write behind it, what the write answers, the route's status
DOORS: list[tuple[str, str, dict[str, Any], Any, str, Any, int]] = [
  ("POST", "share-register/events", {"kind": "anteckning", "event_date": "2026-10-01", "note": "x"}, share_register, "register_share_event", {}, 201),
  ("POST", "share-register/setup", {}, share_register, "complete_share_register_setup", {"holders": 1}, 200),
  ("POST", "share-classes", {"code": "B", "votes_per_share": 1}, corporate, "create_share_class", SHARE_CLASS, 201),
  ("PATCH", f"share-classes/{ID}", {"votes_per_share": 10}, share_register, "update_share_class", SHARE_CLASS, 200),
  ("POST", "roles", {"name": "Bo Ek", "role": "styrelseledamot", "valid_from": "2026-06-15"}, roles, "add_company_role", {"company_role_id": ID}, 201),
  ("POST", f"roles/{ID}/end", {"valid_to": "2026-06-14"}, roles, "end_company_role", {"company_role_id": ID}, 200),
  ("POST", "signatory-rules", {"rule_text": "Firman tecknas av styrelsen", "valid_from": "2026-06-15"}, roles, "set_signatory_rule", {}, 201),
  ("POST", "beneficial-owners/assessments", ASSESSMENT, beneficial_owners, "confirm_beneficial_owners", {}, 201),
  ("PATCH", f"people/{ANNA}", {"city": "Lund"}, people, "save_person_private", {"party_id": ANNA, "personnummer_masked": None}, 200),
  ("PATCH", "settings", {"is_avstamningsbolag": True}, share_register, "set_avstamningsbolag", None, 200),
]


@pytest.mark.parametrize(("method", "path", "body", "module", "write", "answer", "status"), DOORS, ids=[f"{d[0]} {d[1]}" for d in DOORS])
@pytest.mark.parametrize("role", ["member", "owner", "admin"])
async def test_only_an_owner_or_admin_writes(
  role: str,
  method: str,
  path: str,
  body: dict[str, Any],
  module: Any,
  write: str,
  answer: Any,
  status: int,
  client: httpx.AsyncClient,
  session: AsyncSession,
  user: User,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  await make_company(session, user, role=role)
  written = answers(monkeypatch, module, write, done(answer, created=True))
  res = await client.request(method, f"/bolaget/{path}", json=body)
  if role != "member":
    assert res.status_code == status
    assert len(written) == 1
    return
  assert res.status_code == 403
  error = res.json()["error"]
  assert error["code"] == "FORBIDDEN"
  assert error["message"] == "Bara företagets ägare eller en administratör kan göra det här."
  assert error["details"]["required_roles"] == ["owner", "admin"]
  assert written == []
