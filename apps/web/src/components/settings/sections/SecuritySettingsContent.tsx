import { PortStub } from "@/lib/port-stub";

/** Stub of Accounted's src/components/settings/sections/SecuritySettingsContent.tsx (tenancy), the body of
 *  /settings/security (auth.web.01). It throws inside the dashboard's page boundary until tenancy ports it. */
export function SecuritySettingsContent(): never {
  throw new PortStub(
    "src/components/settings/sections/SecuritySettingsContent.tsx:SecuritySettingsContent",
  );
}
