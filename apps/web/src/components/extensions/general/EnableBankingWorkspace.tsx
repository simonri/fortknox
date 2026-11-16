"use client";

import { Button } from "@fortknox/ui/components/button";
import { Link } from "@tanstack/react-router";
import { Landmark, Settings } from "lucide-react";
import type { WorkspaceComponentProps } from "@/lib/extensions/workspace-registry";

export default function EnableBankingWorkspace(
  _props: WorkspaceComponentProps,
) {
  return (
    <div className="flex flex-col items-center justify-center py-16 text-center">
      <Landmark className="h-12 w-12 text-muted-foreground/40 mb-4" />
      <h3 className="text-lg text-foreground">Bankintegration (PSD2)</h3>
      <p className="text-sm text-muted-foreground mt-1 max-w-md">
        Koppla ditt bankkonto under Inställningar för att synka transaktioner
        automatiskt.
      </p>
      <Button asChild variant="outline" className="mt-4">
        <Link to={"/settings/banking" as string}>
          <Settings className="mr-2 h-4 w-4" />
          Gå till bankinställningar
        </Link>
      </Button>
    </div>
  );
}
