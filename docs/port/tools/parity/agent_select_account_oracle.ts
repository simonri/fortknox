/**
 * Oracle for agent.api.04 (part 2): what selectAccount sends the model and makes of its answers, with the model replaced at
 * fetch, and the text gatherUnderlag renders from rows. Recorded by record_agent_api04.py.
 */
import type { SupabaseClient } from "@supabase/supabase-js";
import {
  type SelectAccountInput,
  selectAccount,
} from "@/lib/agent/categorize/select-account";
import { gatherUnderlag } from "@/lib/agent/categorize/underlag";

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
  const body = sent as unknown as {
    system: unknown;
    messages: unknown;
    max_tokens: number;
    tools: [{ input_schema: unknown }];
  };
  return {
    selection,
    system: await sha(JSON.stringify(body.system)),
    message: body.messages,
    schema: body.tools[0].input_schema,
    max_tokens: body.max_tokens,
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
    const chain: unknown = Object.assign(
      Promise.resolve({ data: rows[table] }),
      {
        select: () => chain,
        eq: () => chain,
        maybeSingle: async () => ({ data: document }),
      },
    );
    return chain;
  };
  return gatherUnderlag({ from } as unknown as SupabaseClient, "c", "t", "d");
};
