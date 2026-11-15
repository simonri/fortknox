CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.recurring_invoice_schedules FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER recurring_invoice_schedules_updated_at BEFORE UPDATE ON public.recurring_invoice_schedules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
