import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/HomeDomainSignpost.tsx (reports.web.02), mounted by the dashboard shell (web_shell.web.01):
 * renders nothing until the owner ports it.
 */
export default function HomeDomainSignpost(_props: {
  activeCompanyName: string;
  homedCompanies: { id: string; name: string }[];
  foreignCompanies: { id: string; name: string; domain: string }[];
}) {
  markPortStub("src/components/dashboard/HomeDomainSignpost.tsx:default");
  return null;
}
