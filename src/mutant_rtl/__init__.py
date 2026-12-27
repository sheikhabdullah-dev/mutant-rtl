"""Find the bugs a Verilog testbench misses, and write the tests that catch them."""

__version__ = "0.1.0"


class MutantError(Exception):
    """A problem the user can act on: bad input, a missing tool, a failing testbench."""
