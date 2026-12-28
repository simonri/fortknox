import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/community/DiscordInviteCard.tsx (agent.web.06), the one-time invite above the
 * user menu (DashboardNav): renders nothing until the owner ports it. The API answers showDiscordInvite false meanwhile.
 */
export default function DiscordInviteCard() {
  markPortStub("src/components/community/DiscordInviteCard.tsx:default");
  return null;
}
