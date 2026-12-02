CREATE TRIGGER audit_payment_orders AFTER INSERT OR DELETE ON public.payment_orders FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_payment_orders_update AFTER UPDATE ON public.payment_orders FOR EACH ROW WHEN (((to_jsonb(old.*) - ARRAY['provider_status_at'::text, 'updated_at'::text]) IS DISTINCT FROM (to_jsonb(new.*) - ARRAY['provider_status_at'::text, 'updated_at'::text]))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_payment_order_lifecycle BEFORE UPDATE ON public.payment_orders FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_order_lifecycle();

CREATE TRIGGER freeze_salary_payment_order BEFORE UPDATE ON public.payment_orders FOR EACH ROW EXECUTE FUNCTION public.freeze_salary_payment_order();

CREATE TRIGGER guard_payment_order_delete BEFORE DELETE ON public.payment_orders FOR EACH ROW EXECUTE FUNCTION public.guard_payment_order_delete();

CREATE TRIGGER refuse_payment_orders_truncate BEFORE TRUNCATE ON public.payment_orders FOR EACH STATEMENT EXECUTE FUNCTION public.refuse_payment_order_truncate();

CREATE TRIGGER salary_run_paid_by_bank AFTER UPDATE OF status ON public.payment_orders FOR EACH ROW WHEN (((new.purpose = 'salary'::text) AND (new.status = 'executed'::text) AND (old.status IS DISTINCT FROM 'executed'::text))) EXECUTE FUNCTION public.salary_run_paid_by_bank();

CREATE TRIGGER set_updated_at_payment_orders BEFORE UPDATE ON public.payment_orders FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
