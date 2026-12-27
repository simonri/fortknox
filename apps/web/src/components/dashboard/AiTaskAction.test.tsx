// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AiTaskAction } from "@/components/dashboard/AiTaskAction";
import { AI_TASK_ORDER } from "@/lib/worklist/ai-task";

vi.mock("@/components/dashboard/KvittojaktenButton", () => ({
  KvittojaktenButton: () => <button type="button">kvittojakten</button>,
}));

afterEach(cleanup);

it("only the verifikat without underlag carry an AI action", () => {
  const carrying = AI_TASK_ORDER.filter((category) => {
    render(<AiTaskAction clients={[]} task={{ category, count: 1 }} />);
    const shown = screen.queryByText("kvittojakten") !== null;
    cleanup();
    return shown;
  });
  expect(carrying).toEqual(["verifikat_missing_document"]);
});
