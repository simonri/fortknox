/**
 * Oracle for closing.api.02 (part 2): the capabilities, the eligibility, the omission of the kassaflödesanalys and the
 * completeness check of the årsredovisning, each under the release flags a case names. Recorded by
 * docs/port/tools/parity/record_closing_api02_compliance.py.
 */

type Row = Record<string, any>;

const FLAGS = [
  "NEXT_PUBLIC_K3_ARSREDOVISNING_ENABLED",
  "NEXT_PUBLIC_K3_IXBRL_ENABLED",
  "NEXT_PUBLIC_BOLAGSVERKET_FILING_ENABLED",
];

const modules = () =>
  Promise.all([
    import("@/lib/bokslut/arsredovisning/capabilities"),
    import("@/lib/bokslut/arsredovisning/eligibility"),
    import("@/lib/bokslut/arsredovisning/completeness"),
    import("@/lib/bokslut/arsredovisning/model"),
    import("@/lib/bokslut/ixbrl/k2-mapper"),
    import("@/lib/bokslut/arsredovisning/k3-presentation"),
    import("@/lib/bokslut/arsredovisning/statement-rows"),
  ]);

let loaded: ReturnType<typeof modules> | undefined;

async function load(flags: string[]) {
  FLAGS.forEach((name, index) => {
    process.env[name] = flags[index];
  });
  loaded ??= modules();
  return loaded;
}

export async function capabilities(
  flags: string[],
  entityType: string,
  framework: string,
  eligible: boolean | null,
) {
  const [{ getAnnualReportCapabilities }] = await load(flags);
  return getAnnualReportCapabilities(
    entityType,
    framework as never,
    eligible === null
      ? undefined
      : ({ digital_filing_eligible: eligible } as never),
  );
}

export async function eligibility(flags: string[], input: Row) {
  const [, { evaluateAnnualReportEligibility }] = await load(flags);
  return evaluateAnnualReportEligibility(input as never);
}

export async function completeness(flags: string[], input: Row) {
  const [, , { validateAnnualReportCompleteness }] = await load(flags);
  return validateAnnualReportCompleteness(input as never);
}

export async function cashFlowOmission(
  report: Row,
  eligibilityResult: Row,
  metrics: Row,
  profile: Row,
) {
  const [, , , { applyCashFlowOmission }] = await load(["", "", ""]);
  applyCashFlowOmission(
    report as never,
    eligibilityResult as never,
    metrics as never,
    profile as never,
  );
  return report;
}

/** Whether statements built from one trial balance pass against the iXBRL statements of another. */
export async function ixbrlStatements(
  entityType: string,
  framework: string,
  printed: Row,
  tagged: Row,
) {
  const [, , completenessModule, , mapper, presentation, rows] = await load([
    "",
    "",
    "",
  ]);
  const map = (years: Row): any => {
    const mapping = mapper.mapTrialBalancesToK2(
      years.current as never,
      years.previous as never,
      { legalForm: mapper.k2LegalFormOf(entityType) } as never,
    );
    return framework === "k3"
      ? presentation.toK3Presentation(
          mapping,
          years.current.full as never,
          (years.previous?.full ?? null) as never,
        )
      : mapping;
  };
  const mapping = map(printed);
  const balance = rows.buildBrRows(mapping);
  const report = {
    accounting_framework: framework,
    company: { entity_type: entityType },
    resultatrakning: rows.buildRrRows(mapping),
    balansrakning: {
      assets: balance.assets,
      equity_liabilities: balance.equityLiabilities,
      total_assets: mapping.totals.tillgangar.current,
      total_equity_liabilities: mapping.totals.egetKapitalSkulder.current,
    },
    forvaltningsberattelse: {
      resultatdisposition_amounts: {
        current_year_result: mapping.totals.aretsResultat.current,
      },
    },
  };
  const { rr, br, totals } = map(tagged);
  return completenessModule.validateStatementIntegrity(
    report as never,
    {
      rr,
      br,
      totals,
    } as never,
  );
}
