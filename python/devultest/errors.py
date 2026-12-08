"""The two ways a command stops short. cli.py turns each into an exit code."""

class SetupError(Exception):
    """The run cannot start, or its results could not be trusted: a config file, a path, a
    binary. Exit code 3 - never to be read as a failing game."""


class Refused(Exception):
    """A command declined to do what was asked, for a reason it states. Exit code 1."""