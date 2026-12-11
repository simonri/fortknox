"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/rules/BookingBlocks.tsx (bookkeeping.web.11): Spärrar, what is never booked
 * without a person's review, under the rules on /rules. The page renders it on every load, so it renders nothing
 * instead of throwing; bookkeeping.web.11 replaces this file with the port (with fetchBlocks, blockCriteria and
 * draftToBody).
 */
export default function BookingBlocks() {
  markPortStub("src/components/rules/BookingBlocks.tsx:default");
  return null;
}
