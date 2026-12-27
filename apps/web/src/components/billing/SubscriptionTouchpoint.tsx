import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/billing/SubscriptionTouchpoint.tsx (billing.web.01), the trial countdown in the
 * sidebar and in the phone's menu sheet (DashboardNav): renders nothing until the owner ports it.
 */
export default function SubscriptionTouchpoint(_props: {
  variant: "sidebar" | "mobile";
  onNavigate?: () => void;
}) {
  markPortStub("src/components/billing/SubscriptionTouchpoint.tsx:default");
  return null;
}
