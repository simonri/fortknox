"""Deployment switches, ports of Accounted's src/lib/env/*-switch.ts and signing-seal.ts.

Each reads its variable at call time from `env`, a mapping keyed by Accounted's variable names. Left out, `env` is the
process's settings (`FORTKNOX_<NAME>`, api.settings), as Accounted's functions defaulted to process.env.
"""
