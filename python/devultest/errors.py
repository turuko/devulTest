"""The two ways a command stops short. cli.py turns each into an exit code."""

class SetupError(Exception):
    """The run cannot start, or its results could not be trusted: a config file, a path, a
    binary. Exit code 3 - never to be read as a failing game."""


class Refused(Exception):
    """A command declined to do what was asked, for a reason it states. Exit code 1."""
    

# Exit codes, shared by every command. 3 is a broken setup - never to be read as a failing game.
EXIT_CLEAN, EXIT_FAIL, EXIT_MOVED, EXIT_SETUP = 0, 1, 2, 3