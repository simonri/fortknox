CREATE TRIGGER guard_collections_batch_insert BEFORE INSERT ON public.pending_operations FOR EACH ROW WHEN ((new.operation_type = 'collections_daily_batch'::text)) EXECUTE FUNCTION public.guard_collections_batch_insert();

CREATE TRIGGER guard_reminder_batch_insert BEFORE INSERT ON public.pending_operations FOR EACH ROW WHEN ((new.operation_type = 'reminder_daily_batch'::text)) EXECUTE FUNCTION public.guard_reminder_batch_insert();

CREATE TRIGGER pending_operations_assign_number BEFORE INSERT ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.assign_pending_operation_number();

CREATE TRIGGER pending_operations_immutability BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_immutability();

CREATE TRIGGER pending_operations_input_frozen BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_input_frozen();

CREATE TRIGGER pending_operations_no_delete BEFORE DELETE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_no_delete();

CREATE TRIGGER pending_operations_sync_suggestion AFTER UPDATE OF status ON public.pending_operations FOR EACH ROW WHEN (((old.status IS DISTINCT FROM new.status) AND (new.operation_type = ANY (ARRAY['enable_package'::text, 'disable_package'::text, 'create_grant'::text])))) EXECUTE FUNCTION public.sync_company_suggestion_decision();

CREATE TRIGGER pending_operations_updated_at BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
