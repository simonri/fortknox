/**
 * Type stub of Accounted's src/lib/reminders/overview.ts ReminderOverview (invoicing.api.28, row in
 * docs/port/manifest/stubs/tenancy.csv): the fields SendingSettingsContent reads when the reminders sheet reports a
 * change. invoicing replaces it with the module.
 */
export interface ReminderOverview {
  enabled: boolean;
  enabledAt: string | null;
  schedule: { days: [number, number, number] };
}
