"""Request schemas of the API-key settings routes (ports of the Zod schemas in src/app/api/settings/api-keys)."""

from typing import Annotated

from api.common.zod import RefineCtx, ZNumber, ZodModel, ZString, compile_js_regex, gt, lte, max_len, min_len, uuid, zod_refine

# z.string().uuid(): RFC 9562 variant and version, plus the nil and max UUIDs (Zod 4).
ZOD_UUID_RE = compile_js_regex(
  r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$"
)

type _Uuid = Annotated[ZString, uuid()]


class ApiKeyPatchBody(ZodModel):
  """Three independently optional fields; at least one must be present (an empty body is a 400). null clears the
  limit, widens the allowlist to every company, or sets no read-only company."""

  unattended_commit_limit: Annotated[ZNumber, gt(0), lte(1_000_000_000)] | None = None
  company_ids: Annotated[list[_Uuid], min_len(1), max_len(200)] | None = None
  read_only_company_ids: Annotated[list[_Uuid], max_len(200)] | None = None

  @zod_refine
  def _refine(self) -> "ApiKeyPatchBody":
    ctx = RefineCtx()
    if not self.model_fields_set & {"unattended_commit_limit", "company_ids", "read_only_company_ids"}:
      ctx.add("Ange unattended_commit_limit, company_ids eller read_only_company_ids.")
    ctx.done()
    return self
