CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.chart_of_accounts FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_chart_of_accounts AFTER INSERT OR DELETE OR UPDATE ON public.chart_of_accounts FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER chart_of_accounts_updated_at BEFORE UPDATE ON public.chart_of_accounts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER keep_contract_revenue_account_outside_vat BEFORE INSERT OR UPDATE OF default_vat_treatment, vat_box, default_vat_rate, account_number ON public.chart_of_accounts FOR EACH ROW EXECUTE FUNCTION public.keep_contract_revenue_account_outside_vat();

CREATE TRIGGER trg_chart_of_accounts_default_vat_rate BEFORE INSERT ON public.chart_of_accounts FOR EACH ROW EXECUTE FUNCTION public.set_known_default_vat_rate();
