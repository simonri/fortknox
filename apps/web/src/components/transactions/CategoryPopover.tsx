"use client";

import type { ReactNode } from "react";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/transactions/CategoryPopover.tsx (banking.web.03), the panel the template list
 * opens in beside the clicked chip or button. TemplateApplyButton (bookkeeping.web.07) mounts it only after its
 * "Använd mall" button is clicked, so the button renders and the click throws until banking.web.03 lands. The props
 * keep the original shape.
 */
export function CategoryPopover(_props: {
  anchor: HTMLElement | null;
  onClose: () => void;
  children: ReactNode;
  className?: string;
}): never {
  throw new PortStub(
    "src/components/transactions/CategoryPopover.tsx:CategoryPopover",
  );
}
