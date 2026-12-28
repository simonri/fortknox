/**
 * The largest article file the browser reads. A supplier price list of
 * 165 000 rows (crm#1383) is a few MB to some tens of MB as xlsx or CSV;
 * beyond this the tab itself struggles to hold the workbook.
 *
 * The parse itself (parseArticleFileInBrowser) comes with import_export.api.18, which owns the file.
 */
export const ARTICLE_BROWSER_MAX_FILE_BYTES = 50 * 1024 * 1024;
