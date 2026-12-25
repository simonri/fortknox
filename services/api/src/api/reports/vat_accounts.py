"""The VAT accounts of the momsdeklaration."""

# src/lib/reports/vat-declaration.ts VAT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_INPUT_ACCOUNTS and
# VAT_SETTLEMENT_NET_ACCOUNTS (owner value stubs, RULINGS 1, copied verbatim at the f55bc8614 pin for platform.tests.08's
# kontantmetod-cutoff-new-year-payment; pinned by tests/parity/platform/test_parity_owner_values_and_early_ports.py
# against kontantmetod_vat_owner_values.expected.json.gz). The TS derives the first three from ACCOUNT_RUTA; they are
# spelled out here because the ACCOUNT_RUTA in the service was copied at the previous pin (the vilande 2618/2628/2638/2648 left
# the rutor since, 3913 joined) and the reports port replaces both.
VAT_ACCOUNTS: list[str] = [
  *("2610", "2611", "2612", "2613", "2614", "2615", "2616", "2620", "2621", "2622", "2623", "2624", "2625", "2626"),
  *("2630", "2631", "2632", "2633", "2634", "2635", "2636", "2640", "2641", "2642", "2645", "2646", "2647", "2649"),
  *("3000", "3001", "3002", "3003", "3004", "3100", "3105", "3107", "3108", "3231", "3232", "3233", "3305", "3308"),
  *("3401", "3402", "3403", "3404", "3913", "3980", "3994", "4415", "4416", "4417", "4425", "4426", "4427", "4512"),
  *("4515", "4516", "4517", "4531", "4532", "4533", "4535", "4536", "4537", "4545", "4546", "4547"),
]
VAT_OUTPUT_ACCOUNTS: list[str] = [
  *("2610", "2611", "2612", "2613", "2614", "2615", "2616", "2620", "2621", "2622", "2623", "2624", "2625", "2626"),
  *("2630", "2631", "2632", "2633", "2634", "2635", "2636"),
]
VAT_INPUT_ACCOUNTS: list[str] = ["2640", "2641", "2642", "2645", "2646", "2647", "2649"]
VAT_SETTLEMENT_NET_ACCOUNTS: list[str] = ["2650", "1650"]
