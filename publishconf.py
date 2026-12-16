#!/usr/bin/env python

import os
import sys

# Pelican loads this file from its console-script directory, which does not
# reliably put the repository root on Python's import path.
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from pelicanconf import *  # noqa: E402,F403,F401

SITEURL = "https://avengerpenguin.github.io/exoplanet/"
