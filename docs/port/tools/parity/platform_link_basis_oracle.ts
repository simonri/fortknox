// The link-basis vocabulary and resolveLinkBasis outside an approval over every door and actor, read at the pin for
// platform.tests.09 (tests/pg/link-basis.pg.test.ts): api.common.link_basis (the port of the SQL twin
// resolve_link_basis) and the six link tables' CHECKs are pinned to them (record_platform_owner_values.py).
import {
  type DoorLinkBasis,
  LINK_BASES,
  resolveLinkBasis,
} from "@/lib/links/link-basis";

const SCOPE_ONLY_BASES = [
  "agent_proposed_user_approved",
  "agent_autonomous_within_grant",
  "client_asserted",
];
const ACTORS: Array<string | undefined> = [
  undefined,
  "",
  "user",
  "api_key",
  "mcp_oauth",
  "service_account",
  "agent_chat",
  "cron",
  "system",
  "garbage",
  "API_KEY",
  " cron",
];

export function linkBasisValues(): unknown {
  const doors = LINK_BASES.filter(
    (b) => !SCOPE_ONLY_BASES.includes(b),
  ) as DoorLinkBasis[];
  const grid = doors.flatMap((door) =>
    ACTORS.map((actor) => ({
      door,
      actor: actor ?? null,
      basis: resolveLinkBasis(door, undefined, {
        pendingOperationId: null,
        actorType: actor,
      }).link_basis,
    })),
  );
  return { LINK_BASES: [...LINK_BASES], grid };
}
