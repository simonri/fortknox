"use client";

import { MessageCircle } from "lucide-react";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";

/**
 * Stub of Accounted's src/components/agent/AgentAvatar.tsx (agent.web.01). The transactions inbox
 * (AiCategorizeProposal, ported early by banking.web.02) renders it beside every assistant proposal, so the stub
 * must not throw: it renders the component's own no-avatar fallback (the MessageCircle glyph on a dark circle) and
 * marks itself; the avatar registry (./avatars) comes with the owner.
 */
interface Props {
  avatarId: string | null | undefined;
  size?: "xs" | "sm" | "md" | "lg";
  className?: string;
  alt?: string;
}

const SIZES = {
  xs: { box: "h-5 w-5", icon: "h-2.5 w-2.5" },
  sm: { box: "h-8 w-8", icon: "h-3.5 w-3.5" },
  md: { box: "h-10 w-10", icon: "h-4 w-4" },
  lg: { box: "h-14 w-14", icon: "h-5 w-5" },
};

export default function AgentAvatar({ size = "sm", className, alt }: Props) {
  markPortStub("src/components/agent/AgentAvatar.tsx:default");
  return (
    // biome-ignore lint/a11y/useAriaPropsSupportedByRole: AgentAvatar's own fallback markup, as Accounted renders it
    <span
      className={cn(
        "inline-flex items-center justify-center rounded-full bg-foreground text-background shrink-0",
        SIZES[size].box,
        className,
      )}
      aria-label={alt ?? "Avatar"}
    >
      <MessageCircle className={SIZES[size].icon} />
    </span>
  );
}
