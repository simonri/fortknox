CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_accrual_installments AFTER INSERT OR DELETE OR UPDATE ON public.accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_accrual_installment_delete_guard BEFORE DELETE ON public.accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION public.enforce_accrual_installment_delete_guard();

CREATE TRIGGER enforce_accrual_installment_immutability BEFORE UPDATE ON public.accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION public.enforce_accrual_installment_immutability();

CREATE TRIGGER set_updated_at_accrual_installments BEFORE UPDATE ON public.accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
