CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.skattekonto_transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER update_skattekonto_transactions_updated_at BEFORE UPDATE ON public.skattekonto_transactions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
