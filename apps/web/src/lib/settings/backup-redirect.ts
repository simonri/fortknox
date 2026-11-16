/**
 * Where /settings/backup forwards to (Accounted's src/app/(dashboard)/settings/backup/page.tsx): /import's export
 * view, scrolled to the cloud-backup card. Every query parameter that appears once is carried along (Next handed a
 * repeated one to the page as an array, which it skipped), then `view=export`, set last so an incoming ?view=... can
 * never override the intended view.
 */
export function backupRedirectHref(searchStr: string): string {
  const params = new URLSearchParams(searchStr);
  const qs = new URLSearchParams();
  for (const key of new Set(params.keys())) {
    const values = params.getAll(key);
    if (values.length === 1) qs.set(key, values[0]);
  }
  qs.set("view", "export");
  return `/import?${qs.toString()}#cloud-backup`;
}
