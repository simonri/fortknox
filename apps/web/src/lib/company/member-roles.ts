import type { CompanyRole } from "@/types";

/**
 * The company roles a person can be given under Inställningar > Användare:
 * by an invitation (POST /api/company/members/invite) or by changing the role
 * of a member or a pending invitation (PATCH /api/company/members/[id] and
 * PATCH /api/company/members/invite/[id]). Never 'owner': the owner role is
 * neither granted nor taken there, and the invitation trigger
 * enforce_company_invitation_role refuses it as well. Listed in the order the
 * role pickers show them.
 *
 * Web copy of Accounted's src/lib/company/member-roles.ts (the API side is api.companies.member_roles), copied by
 * tenancy.delta.03 for the members section's role pickers; the body schema stays on the API side.
 */
export const GRANTABLE_COMPANY_ROLES = [
  "viewer",
  "invoicer",
  "member",
  "admin",
] as const satisfies readonly CompanyRole[];

export type GrantableCompanyRole = (typeof GRANTABLE_COMPANY_ROLES)[number];
