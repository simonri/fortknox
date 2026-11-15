"""Imports every module's background jobs, so the worker and the scheduler register their actors and crons.

A module with jobs adds `from api.<module> import jobs as _<module>_jobs  # noqa: F401` here.
"""
