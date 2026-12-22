"""The 2027 salary_payroll_config row: payroll, trips and allowances dated 2027 refuse without it.

Sources, read 2026-12-22:
- Skatteverket, "Belopp och procent, inkomstår 2027" and "Belopp och procentsatser för inkomståret 2027" (version
  2026-12-18): avgifter and their parts, 10.21 % for born 1938-1959, 20.81 % up to 25 000 kr/month for born 2004-2008
  (until 2027-09-30, the engine's window), egenavgifter, SLP, prisbasbelopp, brytpunkt (not yet 67), traktamente,
  milersättning and kostförmån.
- Regeringen, 2026-11-12: inkomstbasbelopp 86 600. Riksgälden: statslåneränta 2.88 % on 2026-11-30.
- Lag (2025:1334) 8 §: växa-stöd on at most 35 000 kr/month.
- Skatteverket's arbetsgivaravgifter and friskvård pages: the 1 000 kr/year floor and the 5 000 kr/year friskvård
  limit, stated without a year.
max_pgi is 7.5 inkomstbasbelopp and sgi_ceiling 10 prisbasbelopp, as in the 2026 row. The sick pay figures and the
reduced avgift age (67 at årets ingång) do not change with the year.

Revision ID: 0015_payroll_config_2027
Revises: 0014_invoicer_membership_helpers
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015_payroll_config_2027"
down_revision: str | None = "0014_invoicer_membership_helpers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  bind = op.get_bind()
  # The table's audit trigger records who seeded the row.
  bind.exec_driver_sql("SELECT set_config('app.actor_type', 'system', true), set_config('app.actor_label', '0015_payroll_config_2027', true)")
  bind.exec_driver_sql("""
    INSERT INTO public.salary_payroll_config (
      config_year,
      avgifter_total, avgifter_alderspension, avgifter_sjukforsakring, avgifter_foraldraforsakring,
      avgifter_efterlevandepension, avgifter_arbetsmarknad, avgifter_arbetsskada, avgifter_allman_loneavgift,
      avgifter_reduced_65plus, avgifter_youth_rate, avgifter_youth_salary_cap,
      avgifter_vaxa_stod_rate, avgifter_vaxa_stod_cap, avgifter_minimum_annual,
      egenavgifter_total, slp_rate,
      prisbasbelopp, inkomstbasbelopp, max_pgi, sgi_ceiling, statlig_skatt_brytpunkt,
      traktamente_heldag, traktamente_halvdag, traktamente_natt,
      milersattning_egen_bil, milersattning_formansbil_fossil, milersattning_formansbil_el,
      kostforman_heldag, kostforman_lunch, kostforman_frukost,
      friskvard_cap, bilforman_slr,
      sjuklon_rate, karensavdrag_factor, max_karensavdrag_per_year,
      reduced_avgift_age
    ) VALUES (
      2027,
      0.3142, 0.1021, 0.0355, 0.0200,
      0.0030, 0.0264, 0.0010, 0.1262,
      0.1021, 0.2081, 25000,
      0.1021, 35000, 1000,
      0.2897, 0.2426,
      59600, 86600, 649500, 596000, 678000,
      300, 150, 150,
      25, 12, 9.50,
      310, 124, 62,
      5000, 0.0288,
      0.80, 0.20, 10,
      67
    )
  """)


def downgrade() -> None:
  op.get_bind().exec_driver_sql("DELETE FROM public.salary_payroll_config WHERE config_year = 2027")
