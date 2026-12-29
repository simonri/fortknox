import type { FormationAnswers } from "@/lib/formation/answers";

/** FormationView of Accounted's src/lib/formation/store.ts, as GET /formation answers it; the store itself is the API's. */
export interface FormationView {
  id: string;
  status: "draft" | "paid" | "submitted" | "set_up" | "cancelled";
  answers: FormationAnswers;
  /**
   * Every answer the documents need is given and breaks no rule, so the
   * package opens. The package is free: nothing else gates it.
   */
  ready: boolean;
  submittedAt: string | null;
  deedDate: string | null;
  companyId: string | null;
  setUpAt: string | null;
}
