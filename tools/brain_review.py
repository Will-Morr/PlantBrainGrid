#!/usr/bin/env python3
"""Trace several mature brains of every species at a checkpoint. See
src/python/plantbraingrid/brain_review.py, or run with --help."""
import os
import sys

_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(_root, "src", "python"))
sys.path.insert(0, _root)

from plantbraingrid.brain_review import main  # noqa: E402

main()
