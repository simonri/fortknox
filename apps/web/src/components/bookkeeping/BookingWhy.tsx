"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/BookingWhy.tsx (bookkeeping.web.09), with its props: the
 * verifikat's "Därför bokades den så" line (who booked it, how and when), read from the suggestion log and the
 * attribution routes bookkeeping has not ported. The Underlag rail mounts it for every booked item, so it renders
 * nothing and marks itself instead of throwing; bookkeeping replaces this file with the port.
 */
export default function BookingWhy(_props: {
  journalEntryId: string;
  variant?: "section" | "inline";
  className?: string;
}) {
  markPortStub("src/components/bookkeeping/BookingWhy.tsx:BookingWhy");
  return null;
}
