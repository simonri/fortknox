CREATE TRIGGER audit_cash_forecast_rows AFTER INSERT OR DELETE OR UPDATE ON public.cash_forecast_rows FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER cash_forecast_rows_same_company BEFORE INSERT OR UPDATE OF company_id, invoice_id, supplier_invoice_id, matched_transaction_id, dimension_value_id ON public.cash_forecast_rows FOR EACH ROW EXECUTE FUNCTION public.cash_forecast_rows_same_company();

CREATE TRIGGER set_updated_at_cash_forecast_rows BEFORE UPDATE ON public.cash_forecast_rows FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
