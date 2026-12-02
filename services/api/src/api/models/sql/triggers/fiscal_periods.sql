CREATE TRIGGER audit_fiscal_periods AFTER INSERT OR DELETE OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER calculate_retention_expiry BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.calculate_retention_expiry();

CREATE TRIGGER enforce_fiscal_year_law BEFORE INSERT OR UPDATE OF period_start, period_end ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.enforce_fiscal_year_law();

CREATE TRIGGER enforce_opening_balance_immutability BEFORE UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.enforce_opening_balance_immutability();

CREATE TRIGGER enforce_period_start_day BEFORE INSERT OR UPDATE OF company_id, period_start ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.enforce_first_of_month_for_subsequent_periods();

CREATE TRIGGER fiscal_periods_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER fiscal_periods_updated_at BEFORE UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER guard_fiscal_period_redate_budgets BEFORE UPDATE OF period_start, period_end ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_fiscal_period_redate_budgets();

CREATE TRIGGER guard_fiscal_period_redate_entries BEFORE UPDATE OF period_start, period_end ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_fiscal_period_redate_entries();

CREATE TRIGGER guard_fiscal_period_tax_depreciation BEFORE UPDATE OF tax_depreciation_method, tax_depreciation_rule, tax_depreciation_opening_value, tax_depreciation_base, tax_depreciation_deduction, tax_depreciation_closing_value, tax_depreciation_calculation ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_fiscal_period_tax_depreciation();

CREATE TRIGGER guard_sie_opening_balance_review BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_sie_opening_balance_review();

CREATE TRIGGER guard_sie_period_hold BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_sie_period_hold();

CREATE TRIGGER guard_sie_read_lease BEFORE UPDATE OF import_hold ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_sie_read_lease();

CREATE TRIGGER guard_state_close_lock BEFORE INSERT OR UPDATE OF is_closed, locked_at, closed_at, closing_entry_id, closed_externally ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.guard_fiscal_period_close_lock();

CREATE TRIGGER seed_fiscal_period_framework AFTER INSERT ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.seed_fiscal_period_framework();

CREATE TRIGGER zz_set_bfl_retention_expiry BEFORE INSERT OR UPDATE ON public.fiscal_periods FOR EACH ROW EXECUTE FUNCTION public.set_bfl_retention_expiry();
