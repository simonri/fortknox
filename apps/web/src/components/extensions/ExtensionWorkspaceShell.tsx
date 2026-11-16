"use client";

import { PageHeader } from "@fortknox/ui/components/page-header";
import type * as React from "react";
import type { ExtensionDefinition } from "@/lib/extensions/types";

export default function ExtensionWorkspaceShell({
  definition,
  children,
}: {
  definition: ExtensionDefinition;
  children: React.ReactNode;
}) {
  return (
    <div className="max-w-5xl mx-auto px-5 py-8 md:px-8 md:py-10 space-y-8">
      <PageHeader title={definition.name} />
      {children}
    </div>
  );
}
