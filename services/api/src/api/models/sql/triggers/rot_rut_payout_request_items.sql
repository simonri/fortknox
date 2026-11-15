CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_request_items FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role_via_parent('rot_rut_payout_requests', 'request_id');

CREATE TRIGGER audit_rot_rut_payout_request_items AFTER INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_request_items FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_single_active_rot_rut_request BEFORE INSERT OR UPDATE OF invoice_id, request_id ON public.rot_rut_payout_request_items FOR EACH ROW EXECUTE FUNCTION public.enforce_single_active_rot_rut_request();

CREATE TRIGGER rot_rut_payout_request_items_block_migration_reset_source_mutat BEFORE INSERT OR DELETE OR UPDATE ON public.rot_rut_payout_request_items FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_rot_rut_item_mutation();

CREATE TRIGGER set_updated_at_rot_rut_payout_request_items BEFORE UPDATE ON public.rot_rut_payout_request_items FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
