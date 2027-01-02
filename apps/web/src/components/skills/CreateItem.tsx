import { PortStub } from "@/lib/port-stub";
import type { ItemKind } from "./hues";

/** Stub of Accounted's src/components/skills/CreateItem.tsx (agent.web.04 part 2), for "Redigera" on AgentDetail. */
export function CreateItem(_props: {
  backHref: string;
  edit?: {
    installationId: string;
    kind: ItemKind;
    name: string;
    description: string;
    body: string;
    onCancel: () => void;
    onSaved: () => Promise<void>;
  };
}): never {
  throw new PortStub("src/components/skills/CreateItem.tsx:CreateItem");
}
