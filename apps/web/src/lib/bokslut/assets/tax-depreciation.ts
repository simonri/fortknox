// The types of Accounted's src/lib/bokslut/assets/tax-depreciation.ts the browser needs: the method and rule
// DepreciationPanel picks between. The calculation is the API's (api.closing.tax_depreciation).

export type TaxDepreciationMethod = "rakenskapsenlig" | "restvarde";
export type TaxDepreciationRule = "huvudregel_30" | "kompletteringsregel_20";
