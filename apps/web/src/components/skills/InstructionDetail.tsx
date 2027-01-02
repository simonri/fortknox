"use client";

// Port of Accounted's src/components/skills/InstructionDetail.tsx.

import { Suspense } from "react";
import { AgentDetail } from "./AgentDetail";
import { CreateItem } from "./CreateItem";
import { CreatorProfile } from "./CreatorProfile";
import { ItemDetail } from "./ItemDetail";

/**
 * One agent instruction's page (a flow, a knowledge pack or a community item), or a community author's page (av.<handle>).
 * The router hands `segment` over decoded, where Next's page passed it as the address spelled it.
 */
export function InstructionDetail({
  segment,
  backHref = "/skills",
}: {
  segment: string;
  backHref?: string;
}) {
  if (segment.startsWith("av."))
    return <CreatorProfile handle={segment.slice(3)} backHref={backHref} />;
  // "Skriv själv": the item page, empty, with fields to fill in (?typ= picks flow, knowledge or analysis).
  if (segment === "ny")
    return (
      <Suspense>
        <CreateItem backHref={backHref} />
      </Suspense>
    );
  // Suspense: the item pages read ?rutin= (a routine chosen in Skriv själv).
  return segment.startsWith("kunskap.") ||
    segment.startsWith("community.") ||
    segment.startsWith("egen.") ||
    segment.startsWith("analys.") ? (
    <Suspense>
      <ItemDetail segment={segment} backHref={backHref} />
    </Suspense>
  ) : (
    <Suspense>
      <AgentDetail segment={segment} backHref={backHref} />
    </Suspense>
  );
}
