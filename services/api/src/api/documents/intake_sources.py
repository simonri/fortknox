"""The canonical intake door ids of lib/intake/sources.ts (documents.api.08).

Typed stub, ported early by platform.delta.08 for src/types/index.ts (InboxChannelContext.intake_source); the
owner ports the sources table and the mapping functions.
"""

from typing import Literal

type IntakeSourceId = Literal[
  "intake_email",
  "mailbox",
  "whatsapp",
  "upload",
  "peppol",
  "partner_api",
  "mcp",
  "migration",
  "system",
  "bank_feed",
  "bank_file",
  "sie",
  "billo",
  "kivra",
  "paypal",
  "portal",
]
