"""Errors with a message for the person running a command. Imports nothing, so any entry point can use it."""


class DamagedStateFile(RuntimeError):
    """A saved state file exists but can't be read, and carrying on without it would lose or repeat work."""


class OutputFailed(Exception):
    """An output (Notion, Obsidian) wrote nothing it was given. The run carries on with the others and reports it."""
