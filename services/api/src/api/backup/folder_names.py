"""Folder names in the person's own storage (port of src/extensions/general/cloud-backup/lib/folder-names.ts)."""

from typing import Final

# The top-level folder in Google Drive. A wire identifier: it already exists in every connected Drive, so renaming it would
# strand those backups. Dropbox needs none: its own Apps/<app name>/ plays the part.
ROOT_FOLDER_NAME: Final = "gnubok"
