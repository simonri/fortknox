import { PortStub } from "@/lib/port-stub";

/** Stub of Accounted's src/components/settings/sections/ApiSettingsContent.tsx (tenancy), the body of /settings/api
 *  (auth.web.01). It throws inside the dashboard's page boundary until tenancy ports it. */
export function ApiSettingsContent(): never {
  throw new PortStub(
    "src/components/settings/sections/ApiSettingsContent.tsx:ApiSettingsContent",
  );
}
