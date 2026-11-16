"use client";

import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useCallback, useEffect, useState } from "react";
import type {
  Deadline,
  DeadlineFormValues,
} from "@/components/deadlines/DeadlineForm";
import {
  type Invoice,
  PaymentCalendar,
} from "@/extensions/general/calendar/components/PaymentCalendar";
import {
  insertDeadline,
  listCalendarCustomers,
  listCalendarDeadlines,
  listCalendarInvoices,
  updateDeadlineCompletion,
} from "@/extensions/general/calendar/lib/workspace-data";
import { guardBrowserWrite } from "@/lib/company/tab-guard";
import type { WorkspaceComponentProps } from "@/lib/extensions/workspace-registry";

// Fortknox: the three supabase-js reads and the two deadline writes are the
// calls of extensions/general/calendar/lib/workspace-data.ts, one per query,
// in the same order; each rejects where the TS threw `error`.
export default function CalendarWorkspace(_props: WorkspaceComponentProps) {
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [deadlines, setDeadlines] = useState<Deadline[]>([]);
  const [customers, setCustomers] = useState<{ id: string; name: string }[]>(
    [],
  );
  const [isLoading, setIsLoading] = useState(true);
  const { toast } = useToast();

  const fetchData = useCallback(async () => {
    setIsLoading(true);

    try {
      const invoicesData = await listCalendarInvoices();

      const deadlinesData = await listCalendarDeadlines();

      const customersData = await listCalendarCustomers();

      setInvoices(invoicesData || []);
      setDeadlines(deadlinesData || []);
      setCustomers(customersData || []);
    } catch {
      toast({
        title: "Kunde inte hämta data",
        variant: "destructive",
      });
    } finally {
      setIsLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const handleDeadlineCreate = async (data: DeadlineFormValues) => {
    // Cross-tab guard (WL-09): browser-direct Supabase write, outside the
    // patched-fetch seam. The blocking dialog is the user feedback.
    if (!guardBrowserWrite()) return;
    try {
      await insertDeadline(data);

      toast({
        title: "Deadline skapad",
        description: "Din deadline har sparats",
      });

      fetchData();
    } catch (error) {
      toast({
        title: "Kunde inte skapa deadline",
        variant: "destructive",
      });
      throw error;
    }
  };

  const handleDeadlineToggle = async (deadline: Deadline) => {
    if (!guardBrowserWrite()) return;
    try {
      await updateDeadlineCompletion(deadline.id, {
        is_completed: !deadline.is_completed,
        completed_at: !deadline.is_completed ? new Date().toISOString() : null,
      });

      toast({
        title: deadline.is_completed
          ? "Markerad som ej klar"
          : "Markerad som klar",
      });

      fetchData();
    } catch {
      toast({
        title: "Kunde inte uppdatera deadline",
        variant: "destructive",
      });
    }
  };

  if (isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-10 w-48" />
        <Skeleton className="h-96 w-full" />
      </div>
    );
  }

  return (
    <PaymentCalendar
      invoices={invoices}
      deadlines={deadlines}
      customers={customers}
      onDeadlineCreate={handleDeadlineCreate}
      onDeadlineToggle={handleDeadlineToggle}
    />
  );
}
