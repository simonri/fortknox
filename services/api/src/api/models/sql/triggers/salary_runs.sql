CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.salary_runs FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER salary_runs_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.salary_runs FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER salary_runs_booked_marks_employer AFTER INSERT OR UPDATE OF status ON public.salary_runs FOR EACH ROW WHEN ((new.status = 'booked'::text)) EXECUTE FUNCTION public.mark_company_pays_salaries_on_booked_run();

CREATE TRIGGER salary_runs_updated_at BEFORE UPDATE ON public.salary_runs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
