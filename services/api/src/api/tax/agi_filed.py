"""When an AGI declaration is on record as filed at Skatteverket (port of src/lib/deadlines/agi-filed.ts, ported early by
salary.delta.01: payroll's late days read it)."""

# agi_declarations statuses that carry Skatteverket's filing receipt.
AGI_RECEIPT_STATUSES: tuple[str, ...] = ("submitted", "accepted")
