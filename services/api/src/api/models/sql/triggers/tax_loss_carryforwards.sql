CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.tax_loss_carryforwards FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_tax_loss_carryforwards AFTER INSERT OR DELETE OR UPDATE ON public.tax_loss_carryforwards FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_tax_loss_carryforwards BEFORE UPDATE ON public.tax_loss_carryforwards FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
