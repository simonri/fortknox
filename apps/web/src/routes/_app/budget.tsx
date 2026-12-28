import { createFileRoute } from "@tanstack/react-router";
import { BudgetLoading } from "@/components/budget/BudgetLoading";
import { BudgetPage } from "@/components/budget/BudgetPage";

/**
 * Budget (accounted#134): the year's budget per resultatkonto, month and
 * dimension, beside the reports that follow it up (Resultatrapport and
 * Resultat per projekt/kostnadsställe take a budget).
 */
export const Route = createFileRoute("/_app/budget")({
  component: BudgetPage,
  pendingComponent: BudgetLoading,
});
