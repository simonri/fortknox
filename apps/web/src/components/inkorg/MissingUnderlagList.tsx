"use client";

import type { Expectation, PurchaseOnTheWay } from "@/lib/inkorg/expectations";
import type { MissingPurchase, RouteContext } from "@/lib/inkorg/missing";
import { markPortStub } from "@/lib/port-stub";
import type { LoadState } from "./use-inkorg-data";

/**
 * Stub of MissingUnderlagList from Accounted's src/components/inkorg/MissingUnderlagList.tsx (documents.web.02,
 * part 2), with its props, for InkorgPage (part 1): Saknar underlag renders nothing and marks itself. The part that
 * ports the list replaces this file.
 */
export function MissingUnderlagList(_props: {
  purchases: MissingPurchase[];
  attached?: ReadonlyMap<string, readonly string[]>;
  state: LoadState;
  routes: RouteContext | null;
  onTheWay: ReadonlyMap<string, PurchaseOnTheWay>;
  expectations: Expectation[] | null;
  busyId: string | null;
  lastOpenedId: string | null;
  onOpen: (id: string) => void;
  onFiles: (purchaseId: string, files: File[]) => void;
  onRetry: () => void;
  portal?: string;
}) {
  markPortStub(
    "src/components/inkorg/MissingUnderlagList.tsx:MissingUnderlagList",
  );
  return null;
}
