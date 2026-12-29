/**
 * Oracle for corporate.api.01 (part 1): what the request schemas of Bolaget, Avtal och åtaganden and Starta aktiebolag
 * answer a body with, the vocabularies their types mirror, and the formation rules. Recorded by
 * docs/port/tools/parity/record_corporate_api01.py.
 */

import { BO_CONTROL_KINDS } from "@/lib/bolaget/beneficial-owners";
import * as filingYear from "@/lib/bolaget/capital/filing-year";
import * as capitalSchemas from "@/lib/bolaget/capital/schemas";
import * as capitalTypes from "@/lib/bolaget/capital/types";
import * as meetingTypes from "@/lib/bolaget/meetings/types";
import * as k10 from "@/lib/bolaget/owner-tax/k10-parameters";
import * as ownerTaxSchemas from "@/lib/bolaget/owner-tax/schemas";
import * as ownerTaxTypes from "@/lib/bolaget/owner-tax/types";
import * as bolagetTypes from "@/lib/bolaget/types";
import * as commitmentSchemas from "@/lib/commitments/schemas";
import * as commitmentTypes from "@/lib/commitments/types";
import * as formationAnswers from "@/lib/formation/answers";
import { BOLAGSVERKET_FEES } from "@/lib/formation/constants";
import { FORMATION_CATALOG } from "@/lib/formation/documents/catalog";
import { firstFiscalYear } from "@/lib/formation/fiscal-year";
import * as formationRules from "@/lib/formation/rules";
import * as registers from "@/lib/operations/bolaget";
import * as capital from "@/lib/operations/bolaget-capital";
import * as meetings from "@/lib/operations/corporate-meetings";

const SCHEMAS: Record<string, any> = {
  ShareEventIn: registers.shareRegisterEventsCreate.input,
  ShareClassCreateIn: registers.shareClassesCreate.input,
  ShareClassUpdateIn: registers.ShareClassUpdateIn,
  ShareClassPatchBody: registers.ShareClassUpdateIn.omit({
    share_class_id: true,
  }),
  CompanyRoleCreateIn: registers.companyRolesCreate.input,
  CompanyRoleEndIn: registers.CompanyRoleEndIn,
  CompanyRoleEndBody: registers.CompanyRoleEndIn.omit({
    company_role_id: true,
  }),
  SignatoryRuleSetIn: registers.signatoryRulesSet.input,
  BeneficialOwnersConfirmIn: registers.beneficialOwnersConfirm.input,
  DividendCreateIn: capital.dividendsCreate.input,
  ShareholderContributionCreateIn: capital.shareholderContributionsCreate.input,
  CapitalChangeCreateIn: capital.capitalChangesCreate.input,
  CreateMeetingIn: meetings.CreateMeetingIn,
  UpdateMeetingIn: meetings.UpdateMeetingIn,
  MeetingPatchBody: meetings.UpdateMeetingIn.omit({
    corporate_meeting_id: true,
  }),
  RecordDecisionIn: meetings.RecordDecisionIn,
  DecisionBody: meetings.RecordDecisionIn.omit({ corporate_meeting_id: true }),
  DividendBookBody: capitalSchemas.DividendBookBody,
  DividendPayBody: capitalSchemas.DividendPayBody,
  CapitalChangeBookBody: capitalSchemas.CapitalChangeBookBody,
  LedgerDividendBody: capitalSchemas.LedgerDividendBody,
  Ku31SettingsBody: capitalSchemas.Ku31SettingsBody,
  K10InputsBody: ownerTaxSchemas.K10InputsBody,
  OwnerLoanCreateBody: ownerTaxSchemas.OwnerLoanCreateBody,
  OwnerLoanUpdateBody: ownerTaxSchemas.OwnerLoanUpdateBody,
  LoanInterestBody: ownerTaxSchemas.LoanInterestBody,
  CreateAgreementBody: commitmentSchemas.CreateAgreementSchema,
  UpdateAgreementBody: commitmentSchemas.UpdateAgreementSchema,
  EndAgreementBody: commitmentSchemas.EndAgreementSchema,
  CreateSecurityBody: commitmentSchemas.CreateSecuritySchema,
  UpdateSecurityBody: commitmentSchemas.UpdateSecuritySchema,
  CreateGroupLinkBody: commitmentSchemas.CreateGroupLinkSchema,
  UpdateGroupLinkBody: commitmentSchemas.UpdateGroupLinkSchema,
  FormationAnswersSchema: formationAnswers.formationAnswersSchema,
};

export const schemaNames = () => Object.keys(SCHEMAS);

/** The fields of a schema in their order, with the options of the enum ones. */
export function schemaFields(name: string) {
  const options = (field: any): unknown[] => {
    let inner = field;
    while (inner?.def?.innerType) inner = inner.def.innerType;
    return inner?.options && inner.def.type === "enum" ? inner.options : [];
  };
  return Object.entries(SCHEMAS[name].shape).map(([key, field]) => [
    key,
    options(field),
  ]);
}

export function schemaAnswer(name: string, body: unknown) {
  const parsed = SCHEMAS[name].safeParse(body);
  if (parsed.success) return { data: parsed.data };
  return {
    issues: parsed.error.issues.map((i: any) => ({
      code: i.code,
      path: i.path,
      message: i.message,
    })),
  };
}

const plain = (module: Record<string, unknown>) =>
  Object.fromEntries(
    Object.entries(module).filter(
      ([, value]) => typeof value !== "function" && !(value instanceof RegExp),
    ),
  );

export const vocabulary = () => ({
  types: plain(bolagetTypes),
  capital: plain(capitalTypes),
  owner_tax: plain(ownerTaxTypes),
  meetings: plain(meetingTypes),
  commitments: plain(commitmentTypes),
  k10: plain(k10),
  beneficial_owners: { BO_CONTROL_KINDS },
  answers: Object.fromEntries(
    Object.entries(plain(formationAnswers)).filter(
      ([key]) => key === key.toUpperCase(),
    ),
  ),
  rules: plain(formationRules),
  constants: { BOLAGSVERKET_FEES },
  loan_account_pattern: ownerTaxTypes.LOAN_ACCOUNT_PATTERN.source,
  catalog: FORMATION_CATALOG.map(({ slug, titleKey, formats }) => ({
    slug,
    titleKey,
    formats,
  })),
});

/** The small functions beside the vocabularies, by module and name. */
export function call(module: string, name: string, args: unknown[]) {
  const modules: Record<string, any> = {
    capital: capitalTypes,
    owner_tax: ownerTaxTypes,
    meetings: meetingTypes,
    commitments: commitmentTypes,
    filing_year: filingYear,
    k10,
    fiscal_year: { firstFiscalYear },
    rules: formationRules,
  };
  return modules[module][name](...args);
}

/** The formation rules over a set of answers. */
export function formation(raw: unknown) {
  const a = formationAnswers.formationAnswersSchema.parse(raw);
  return {
    issues: formationRules.checkAnswers(a),
    owners: formationRules.beneficialOwners(a),
    quota: formationAnswers.quotaValue(a),
    name: formationAnswers.primaryName(a),
    founders: formationAnswers.founders(a).map((p) => p.id),
    board: formationAnswers.boardMembers(a).map((p) => p.id),
    deputies: formationAnswers.deputies(a).map((p) => p.id),
    documents: FORMATION_CATALOG.filter((entry) => entry.available(a)).map(
      (entry) => entry.slug,
    ),
  };
}
