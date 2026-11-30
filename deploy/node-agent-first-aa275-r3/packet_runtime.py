"""Interpreter and explicit gate checks for the private release packet."""
import sys

def ensure_unoptimized():
    if sys.flags.optimize != 0:
        raise RuntimeError('OPTIMIZED_PYTHON_REFUSED')

# Refuse before importing controller helpers, reading approvals, or doing work.
ensure_unoptimized()

def require(condition, reason):
    if not condition:
        # Preserve the packet's existing exception contract without an assert
        # statement: Python -O/-OO cannot remove this check or its error code.
        raise AssertionError(reason)
