import { useLocation } from "@tanstack/react-router";
import { type ReactNode, useEffect } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/MainContainer.tsx (reports.web.02), mounted by the dashboard shell
 * (web_shell.web.01): the padded canvas with the per-company key and the scroll reset, without the full-bleed routes
 * and the SIE import hold banner, until the owner ports it.
 */
export function MainContainer({
  companyId,
  children,
}: {
  companyId: string | null;
  children: ReactNode;
}) {
  markPortStub("src/components/dashboard/MainContainer.tsx:MainContainer");
  const { pathname } = useLocation();
  useEffect(() => {
    if (pathname) document.getElementById("main-content")?.scrollTo(0, 0);
  }, [pathname]);
  return (
    <div key={companyId ?? ""} className="px-4 pb-8 pt-4 md:px-6">
      {children}
    </div>
  );
}
