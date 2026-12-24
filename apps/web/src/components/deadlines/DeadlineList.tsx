import { markPortStub } from "@/lib/port-stub";
import type { Deadline } from "@/types";

interface DeadlineListProps {
  deadlines: Deadline[];
  onDeadlineToggle: (deadline: Deadline) => Promise<void>;
  onDeadlineEdit: (deadline: Deadline) => void;
}

/** Stub until part 3 of tax.web.01 ports src/components/deadlines/DeadlineList.tsx: renders nothing. */
export function DeadlineList(_props: DeadlineListProps) {
  markPortStub("src/components/deadlines/DeadlineList.tsx:DeadlineList");
  return null;
}
