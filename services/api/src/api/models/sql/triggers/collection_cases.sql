CREATE TRIGGER collection_case_invoice_guard BEFORE INSERT OR UPDATE OF company_id, invoice_id, connection_id ON public.collection_cases FOR EACH ROW EXECUTE FUNCTION public.collection_case_invoice_guard();

CREATE TRIGGER collection_cases_updated_at BEFORE UPDATE ON public.collection_cases FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER collection_forward_case_failed AFTER UPDATE OF submission_status ON public.collection_cases FOR EACH ROW WHEN (((new.submission_status = 'failed'::text) AND (old.submission_status IS DISTINCT FROM 'failed'::text))) EXECUTE FUNCTION public.collection_forward_case_failed();
