CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_requests FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_rot_rut_payout_requests AFTER INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_requests FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_rot_rut_request_reactivation BEFORE UPDATE OF status ON public.rot_rut_payout_requests FOR EACH ROW EXECUTE FUNCTION public.enforce_rot_rut_request_reactivation();

CREATE TRIGGER rot_rut_payout_requests_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_requests FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER set_updated_at_rot_rut_payout_requests BEFORE UPDATE ON public.rot_rut_payout_requests FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
