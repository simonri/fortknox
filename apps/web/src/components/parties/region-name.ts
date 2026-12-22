// Port of Accounted's src/components/parties/region-name.ts (parties.web.04), ported early by parties.delta.02.
export function regionName(code: string, locale: string): string {
  try {
    return new Intl.DisplayNames([locale], { type: "region" }).of(code) ?? code;
  } catch {
    return code;
  }
}
