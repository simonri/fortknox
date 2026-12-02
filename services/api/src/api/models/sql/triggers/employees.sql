CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.employees FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_employees_pay_basis AFTER INSERT OR UPDATE ON public.employees FOR EACH ROW EXECUTE FUNCTION public.audit_employee_pay_basis();

CREATE TRIGGER employees_assign_spec_number BEFORE INSERT ON public.employees FOR EACH ROW EXECUTE FUNCTION public.assign_specification_number();

CREATE TRIGGER employees_updated_at BEFORE UPDATE ON public.employees FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_enforce_ef_no_owner_employee BEFORE INSERT OR UPDATE OF employment_type ON public.employees FOR EACH ROW EXECUTE FUNCTION public.enforce_ef_no_owner_employee();
