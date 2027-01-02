/*
 * Port of Accounted's src/app/(dashboard)/__tests__/pending-approve-drops-row.test.ts (web_shell.delta.01). The suite reads its
 * subjects at their Fortknox places (./-source-pins.ts) and waits, skipped, while one of them is not at the
 * f55bc8614 pin: WAITING names each with the chunk that brings it there, and the suite runs once that chunk closes.
 */
/**
 * /pending, approving rows one by one: an approved row stayed in the list
 * (with its Godkänn re-enabled) until the refetch landed, seconds on a long
 * queue. The next click at the same spot hit that row again, the commit route
 * answered 409, and the page toasted "Misslyckades" for an approval that went
 * through; the confirm dialog stayed open for more of the same. The row now
 * leaves the list as soon as the approval answers, and a 409 for an operation
 * that is no longer pending reads as "already handled".
 * Approvals now run through a queue: the row is hidden on the click and the
 * approvals are sent one at a time, so no button waits on another row.
 * Components are not rendered in this suite (vitest runs in `node`), so the
 * wiring is pinned on the page source and the copy on the message files.
 */
import { describe, expect, it } from "vitest";
import enCatalog from "@/messages/en.json";
import svCatalog from "@/messages/sv.json";
import { subjectSource, waitingFor } from "./-source-pins";

const sv: any = svCatalog;
const en: any = enCatalog;
const WAITING = waitingFor({
  "app/(dashboard)/pending/page.tsx": "agent.web.01",
  "messages pending.*": "web_shell.delta.04/.05",
});

/** Source and expectation alike without whitespace, trailing commas and quote style: the port is laid out by the formatter. */
const flat = (source: string) =>
  source
    .replace(/\s+/g, "")
    .replace(/'/g, '"')
    .replace(/;/g, "")
    .replace(/,(?=[)\]}])/g, "");

const page = flat(subjectSource("app/(dashboard)/pending/page.tsx"));
const sendApproval = page.slice(
  page.indexOf(flat("async function sendApproval(")),
  page.indexOf(flat("function queueApproval(")),
);
const queueApproval = page.slice(
  page.indexOf(flat("function queueApproval(")),
  page.indexOf(flat("async function handleCommit()")),
);

describe.skipIf(WAITING.length > 0)("/pending approve", () => {
  it("drops the approved row from the list before the refetch", () => {
    const okAt = sendApproval.indexOf(
      flat("const signingUrl = signingUrlOf(json.data)"),
    );
    expect(okAt).toBeGreaterThan(-1);
    expect(
      sendApproval.indexOf(flat("dropFromList(op.id)"), okAt),
    ).toBeGreaterThan(okAt);
    // The refetch belongs to the queue, once it has drained.
    expect(sendApproval).not.toContain(flat("afterResolve"));

    const drop = page.slice(
      page.indexOf(flat("function dropFromList(")),
      page.indexOf(flat("async function sendApproval(")),
    );
    expect(drop).toContain(
      flat("setOperations((prev) => prev.filter((o) => o.id !== id))"),
    );
    // Only a row that was on screen lowers the count.
    expect(drop).toContain(
      flat("if (!operationsRef.current.some((o) => o.id === id)) return"),
    );
  });

  it("reads a 409 for an operation no longer pending as already handled, not as a failure", () => {
    const notPendingAt = sendApproval.indexOf(
      flat("code === 'PENDING_OPERATION_NOT_PENDING'"),
    );
    const throwAt = sendApproval.indexOf(flat("if (!res.ok) throw"));
    expect(notPendingAt).toBeGreaterThan(-1);
    expect(notPendingAt).toBeLessThan(throwAt);
    const branch = sendApproval.slice(
      notPendingAt,
      sendApproval.indexOf(flat("return"), notPendingAt),
    );
    expect(branch).toContain(flat("title: t('already_resolved')"));
    expect(branch).not.toContain(flat("variant: 'destructive'"));
    expect(branch).toContain(flat("dropFromList(op.id)"));
    expect(sv.pending.already_resolved).toBe("Redan hanterad");
    expect(en.pending.already_resolved).toBe("Already handled");
  });

  // crm#1618: a "Godkänd" toast opened top-right, over the next row's
  // Godkänn and Avvisa, and stayed while the pointer rested on it, so
  // approving rows in a row meant closing a toast before each click. The row
  // leaving the list is the confirmation; failures and a 409 still toast, and
  // a filing that needs a BankID signature opens its signing step.
  it("confirms a plain approval by the row leaving the list, not by a toast", () => {
    const okAt = sendApproval.indexOf(
      flat("const signingUrl = signingUrlOf(json.data)"),
    );
    const success = sendApproval.slice(
      okAt,
      sendApproval.indexOf(flat("} catch (err) {")),
    );
    expect(success).not.toContain(flat("toast("));
    expect(success).toContain(
      flat("setSigningPrompt({ title: op.title, url: signingUrl })"),
    );
    expect(success).toContain(flat("dropFromList(op.id)"));
    expect(sendApproval).not.toContain(flat('title: "Godkänd"'));
    // A failure still says so, and names the proposal.
    const failure = sendApproval.slice(
      sendApproval.indexOf(flat("} catch (err) {")),
    );
    expect(failure).toContain(flat("variant: 'destructive'"));
    expect(failure).toContain(flat("t('approve_failed', { title: op.title })"));
  });

  it("hides the row on the click and sends approvals one at a time", () => {
    const hideAt = queueApproval.indexOf(
      flat("setApprovingIds((prev) => new Set(prev).add(op.id))"),
    );
    const chainAt = queueApproval.indexOf(flat("approvalChain.current"));
    expect(hideAt).toBeGreaterThan(-1);
    expect(chainAt).toBeGreaterThan(hideAt);
    expect(queueApproval).toContain(
      flat(
        "approvalChain.current.then(() => sendApproval(op, expectedDuplicateJournalEntryId, acknowledgedWarnings))",
      ),
    );
    expect(page).toContain(flat("if (approvingIds.has(op.id)) return false"));
  });

  it("brings a refused row back and refetches once, when the queue has drained", () => {
    const settled = queueApproval.slice(
      queueApproval.indexOf(flat(".finally(")),
    );
    expect(settled).toContain(flat("next.delete(op.id)"));
    expect(settled).toContain(
      flat("if (approvalsLeft.current === 0) afterResolveRef.current()"),
    );
    // sendApproval never throws, so the chain cannot stall on a failure.
    expect(sendApproval).toMatch(/^asyncfunctionsendApproval\([^)]*\)\{try\{/);
  });
});
