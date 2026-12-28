"""K3 (BFNAR 2012:1) and uppskjuten skatt on obeskattade reserver (src/lib/bokslut/tax-provision/latent-tax-calculator.ts).

In a juridisk person K3 kap. 29 (29.37) keeps obeskattade reserver gross: the uppskjuten skatt attributable to them is not
recognised separately, so the engine books no 8940/2240 entry on them. The 79.4 / 20.6 split into equity and uppskjuten
skatteskuld belongs to koncernredovisning and to analytical figures such as justerat eget kapital in soliditet (equity
portion = obeskattade reserver x (1 - rate)), which is what this rate is for: the Swedish bolagsskatt since 2021."""

LATENT_TAX_DEFAULT_RATE = 0.206
