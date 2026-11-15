<!-- Carried from Accounted's docs/reference/README.md (dev_knowledge.knowledge.03); the files below are byte-identical copies. -->

# Reference materials

Versioned upstream documents used to validate generated accounting reports:

- `bokslut/taxonomi/`: taxonomy package and element lists consumed by `npm run taxonomy:generate` and checked by `npm run taxonomy:check`.
- `bokslut/exempel/`: the official annual-report example used by the iXBRL golden tests.

Keep these files byte-identical to their upstream originals. They are maintained build and test inputs.

In Fortknox the consumers are the ledger module's port of `scripts/generate-taxonomy-registry.ts` (ledger.script.01; Accounted's `npm run taxonomy:generate` and `taxonomy:check`), which writes the closing module's taxonomy registry, and the closing module's iXBRL golden tests. Until they land these files are kept as inputs, unchanged.
