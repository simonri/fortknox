import { useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { BookingScreen } from "@/components/bookkeeping/BookingScreen";
import { useBookingScreenEnabled, useCompany } from "@/contexts/CompanyContext";
import {
  type BookingScreenSubject,
  parseBookingScreenBack,
  parseBookingScreenSubject,
} from "@/lib/bookkeeping/booking-screen";
import type { AvailableInboxDoc } from "@/lib/documents/inbox-available";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import type { Transaction } from "@/types";

/**
 * /bokfor: the booking screen, per company behind BOOKING_SCREEN_COMPANY_IDS.
 *
 * `?transaktion=<id>` books that bank row (`&konto=` prefills the counter
 * account, `&underlag=` holds the inbox document found for it as its
 * underlag while that document is still free and the row has none of its
 * own), no query opens an empty verifikation; `&tillbaka=` names the
 * list to return to, with its filters (safeReturnPath). Outside the rollout the
 * address sends the person to the door it stands in for: the bank rows for a
 * row, the verifikat list's empty verifikat otherwise. The row is read within
 * the active company, so a row of another company is not found.
 *
 * Port of Accounted's src/app/(dashboard)/bokfor/page.tsx. Fortknox: the rollout is the dashboard context's
 * bookingScreen, and the row with the document found for it is GET /bookkeeping/booking-screen, never kept between
 * two openings, as the server page read it on each. redirectInvoicerOffPage waits for auth's invoicer page guard
 * (FOLLOWUPS), as on the other dashboard pages.
 */
export const Route = createFileRoute("/_app/bokfor")({
  component: BookingScreenRoute,
});

type TransactionSubject = Extract<
  BookingScreenSubject,
  { kind: "transaction" }
>;

interface BookingScreenRead {
  transaction: Transaction;
  found: AvailableInboxDoc | null;
  found_failed: boolean;
}

function BookingScreenRoute() {
  const params = useSearchParams();
  const { company } = useCompany();
  const enabled = useBookingScreenEnabled();
  const query = Object.fromEntries(
    [...new Set(params.keys())].map((key) => [key, params.getAll(key)]),
  );
  const subject = parseBookingScreenSubject(query);
  const back = parseBookingScreenBack(query);
  const open = company !== null && enabled;
  useReplaceRedirect(
    open
      ? null
      : subject.kind === "transaction"
        ? (back ?? "/transactions")
        : "/bookkeeping?new",
  );
  if (!open) return null;
  // One screen per row: stepping to the next row (same route, new query) must
  // start fresh, never keep the last row's filled-in lines or state.
  if (subject.kind === "voucher")
    return (
      <BookingScreen
        key="voucher"
        transaction={null}
        account={null}
        found={null}
        back={back}
      />
    );
  return (
    <TransactionBookingScreen
      companyId={company.id}
      subject={subject}
      back={back}
    />
  );
}

function TransactionBookingScreen({
  companyId,
  subject,
  back,
}: {
  companyId: string;
  subject: TransactionSubject;
  back: string | null;
}) {
  const { data } = useSuspenseQuery({
    queryKey: [
      "booking-screen",
      companyId,
      subject.transactionId,
      subject.foundItemId ?? null,
    ],
    queryFn: async (): Promise<BookingScreenRead | null> => {
      const params = new URLSearchParams({
        transaktion: subject.transactionId,
      });
      if (subject.foundItemId) params.set("underlag", subject.foundItemId);
      const res = await apiFetch(`/bookkeeping/booking-screen?${params}`, {
        cache: "no-store",
      });
      if (res.status === 404) return null;
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return ((await res.json()) as { data: BookingScreenRead }).data;
    },
    gcTime: 0,
  });
  if (!data) throw notFound();
  const { transaction, found, found_failed: foundFailed } = data;
  return (
    <BookingScreen
      key={`${subject.transactionId}:${subject.account ?? ""}:${found?.inbox_item_id ?? ""}:${subject.picked ? "vald" : ""}`}
      transaction={transaction}
      account={subject.account}
      found={found}
      foundFailed={foundFailed}
      picked={subject.picked === true}
      back={back}
    />
  );
}
