"""LÄSMIG.txt of the backups (src/lib/reports/archive-readme.ts). Stub (PLAN 4.10): reports.api.02 ports it."""

from api.common.port_stub import PortStub


def build_drive_folder_readme(*, company_name: str, org_number: str | None, generated_at: str, app_name: str | None = None) -> str:
  """buildDriveFolderReadme: the folder map of the cloud backup (one Arkiv <år>.zip per räkenskapsår, and Grunddata.zip),
  uploaded beside the archives and put inside Grunddata.zip."""
  raise PortStub("src/lib/reports/archive-readme.ts:buildDriveFolderReadme")
