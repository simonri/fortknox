"""The company roles a person can be given under Inställningar > Användare (port of src/lib/company/member-roles.ts,
ported early by tenancy.delta.01).

By an invitation (POST /company/members/invite) or by changing the role of a member or a pending invitation (PATCH
/company/members/{id} and PATCH /company/members/invite/{id}). Never 'owner': the owner role is neither granted nor
taken there, and the invitation trigger enforce_company_invitation_role refuses it as well. Listed in the order the
role pickers show them.
"""

from typing import Literal, get_args

from api.common.zod import ZodModel

type GrantableCompanyRole = Literal["viewer", "invoicer", "member", "admin"]

GRANTABLE_COMPANY_ROLES: tuple[GrantableCompanyRole, ...] = get_args(GrantableCompanyRole.__value__)


class CompanyRoleChangeSchema(ZodModel):
  """Body of a role change: one of the grantable roles."""

  role: GrantableCompanyRole
