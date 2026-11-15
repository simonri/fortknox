CREATE TRIGGER guard_kontantmetod_cutoff_entry BEFORE INSERT ON public.kontantmetod_cutoff_entries FOR EACH ROW EXECUTE FUNCTION public.guard_kontantmetod_cutoff_entry();
