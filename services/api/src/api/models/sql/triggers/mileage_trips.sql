CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.mileage_trips FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_mileage_trips AFTER INSERT OR DELETE OR UPDATE ON public.mileage_trips FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER block_booked_mileage_trip_deletion BEFORE DELETE ON public.mileage_trips FOR EACH ROW EXECUTE FUNCTION public.block_booked_mileage_trip_deletion();

CREATE TRIGGER enforce_booked_mileage_trip_immutability BEFORE UPDATE ON public.mileage_trips FOR EACH ROW EXECUTE FUNCTION public.enforce_booked_mileage_trip_immutability();

CREATE TRIGGER set_updated_at_mileage_trips BEFORE UPDATE ON public.mileage_trips FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
