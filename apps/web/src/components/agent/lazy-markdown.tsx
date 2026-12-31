import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/agent/lazy-markdown.ts (agent.web.06): the markdown chunk never becomes ready, so
 * a surface keeps the plain text it shows while the chunk loads, until the owner ports it.
 */
export function MarkdownMessage({ text }: { text: string }) {
  markPortStub("src/components/agent/lazy-markdown.ts:MarkdownMessage");
  return <p className="whitespace-pre-wrap">{text}</p>;
}

export function useMarkdownReady(): boolean {
  markPortStub("src/components/agent/lazy-markdown.ts:useMarkdownReady");
  return false;
}
