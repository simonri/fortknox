"use client";

import { forwardRef } from "react";
import type { TheaterModel } from "@/lib/import/theater-model";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/TheaterCanvas.tsx (import_export.web.04), with its handle and props, for
 * ArcimMigrationTheater (integrations_core.web.01). Rendering it throws until the import_export module ports the
 * canvas.
 */
export interface TheaterCanvasHandle {
  spawn: (kind: NodeKind, wave?: number) => void;
  pulse: () => void;
  feed: (ms: number) => void;
}

type NodeKind = "hub" | "ring" | "bucket" | "account" | "counterparty";

const TheaterCanvas = forwardRef<
  TheaterCanvasHandle,
  {
    model: TheaterModel;
    /** Settled: everything born at mount, camera home, breathing only. */
    settled?: boolean;
    className?: string;
  }
>(function TheaterCanvas() {
  throw new PortStub("src/components/import/TheaterCanvas.tsx:default");
});

export default TheaterCanvas;
