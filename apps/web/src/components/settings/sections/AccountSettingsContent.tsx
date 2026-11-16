import { PortStub } from "@/lib/port-stub";

/** Stub of Accounted's src/components/settings/sections/AccountSettingsContent.tsx (tenancy.web.06), the body of
 *  /settings/account (auth.web.01). It throws inside the dashboard's page boundary until tenancy ports it. */
export function AccountSettingsContent(): never {
  throw new PortStub(
    "src/components/settings/sections/AccountSettingsContent.tsx:AccountSettingsContent",
  );
}
