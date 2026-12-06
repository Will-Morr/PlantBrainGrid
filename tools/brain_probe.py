#!/usr/bin/env python3
"""Characterize what a plant's brain executes and changes. See
src/python/plantbraingrid/brain_probe.py, or run with --help."""
import os
import sys

_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(_root, "src", "python"))
sys.path.insert(0, _root)

from plantbraingrid.brain_probe import main  # noqa: E402

main()
