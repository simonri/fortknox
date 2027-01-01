/**
 * Oracle for agent.api.04 (part 2): what selectAccount sends the model and makes of its answers, with the model replaced at
 * fetch, and the text gatherUnderlag renders from rows. Recorded by record_agent_api04.py.
 */
import type { SupabaseClient } from "@supabase/supabase-js";

import { gatherUnderlag } from "@/lib/agent/categorize/underlag";
import {
  selectAccount,
  type SelectAccountInput,
} from "@/lib/agent/categorize/select-account";

process.env.AI_PROVIDER = "anthropic";
process.env.ANTHROPIC_API_KEY = "test";

const sha = async (text: string) =>
  Buffer.from(
    await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)),
  ).toString("hex");

// The SDK keeps the fetch it was made with, so there is one for every case.
let answers: unknown[] = [];
let sent: Record<string, unknown> | null = null;
globalThis.fetch = (async (_url: unknown, init: { body: string }) => {
  const body = JSON.parse(init.body);
  if (!body.messages) return new Response("[]", { status: 200 });
  sent = body;
  return Response.json({
    id: "m",
    type: "message",
    role: "assistant",
    model: "m",
    stop_reason: "tool_use",
    usage: { input_tokens: 1, output_tokens: 1 },
    content: [
      {
        type: "tool_use",
        id: "t",
        name: "account_selection",
        input: answers.shift(),
      },
    ],
  });
}) as unknown as typeof fetch;

export const selected = async (input: SelectAccountInput, picks: unknown[]) => {
  answers = [...picks];
  const { model: _model, ...selection } = await selectAccount(input);
  const body = sent as unknown as Record<string, never> | null;
  const tool = (body?.tools as never as { input_schema: unknown }[])[0]!;
  return {
    selection,
    system: await sha(JSON.stringify(body?.system)),
    message: body?.messages,
    schema: tool.input_schema,
    max_tokens: body?.max_tokens,
  };
};

export const underlag = (
  receipts: unknown[],
  inbox: unknown[],
  document: unknown,
) => {
  const rows: Record<string, unknown[]> = {
    receipts,
    invoice_inbox_items: inbox,
  };
  const from = (table: string) => {
    const chain = {
      select: () => chain,
      eq: () => chain,
      maybeSingle: async () => ({ data: document }),
      then: (resolve: (v: unknown) => unknown) =>
        resolve({ data: rows[table] }),
    };
    return chain;
  };
  return gatherUnderlag(
    { from } as unknown as SupabaseClient,
    "c",
    "t",
    "d",
  );
};
