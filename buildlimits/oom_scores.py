"""Compiler ranking policy shared by settings and process control."""

DEFAULT_SCORE = 800
# The kernel's range is -1000 to 1000, but a negative score needs privilege and
# would rank the compile *below* the control plane, so it is never valid here.
MIN_SCORE = 0
MAX_SCORE = 1000
