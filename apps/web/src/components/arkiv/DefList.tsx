import type { ReactNode } from "react";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/arkiv/DefList.tsx (arkiv.web.01): the Section of an Arkiv record, with its
 * props, for SigningRequestsSection (corporate.web.04), which only the Arkiv record draws. Rendering it throws until
 * arkiv ports it.
 */
export function Section(_props: {
  title: string;
  help?: string;
  children: ReactNode;
  className?: string;
}): never {
  throw new PortStub("src/components/arkiv/DefList.tsx:Section");
}
