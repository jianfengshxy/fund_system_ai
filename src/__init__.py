"""
Project package bootstrap.

The repository keeps the historical on-disk directory name ``src/API``.
The refactor branch standardizes imports to ``src.api.*``. On case-sensitive
filesystems these are different package names, so we register ``src.api`` as a
runtime alias of ``src.API`` here.
"""

from importlib import import_module
import sys


_legacy_api_pkg = import_module("src.API")
sys.modules.setdefault("src.api", _legacy_api_pkg)
setattr(sys.modules[__name__], "api", _legacy_api_pkg)
