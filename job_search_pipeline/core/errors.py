"""Errors that end a command with a message for the person running it. Imports nothing, so any entry point can use it."""


class DamagedStateFile(RuntimeError):
    """A saved state file exists but can't be read, and carrying on without it would lose or repeat work."""
