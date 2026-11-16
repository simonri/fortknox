import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/settings/sections/AssistantSettingsContent.tsx (tenancy.web.06), the body of a settings page tenancy.web.01
 * routes: renders nothing until that chunk ports it (the settings shell, rail and page header around it are live).
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function AssistantSettingsContent(_props: { agentsEnabled: boolean }) {
  markPortStub(
    "src/components/settings/sections/AssistantSettingsContent.tsx:AssistantSettingsContent",
  );
  return null;
}
