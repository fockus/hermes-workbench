"""Use the Hermes YAML policy with support for older hosts."""

from importlib import import_module

try:
    _parser = import_module("hermes_yaml")
except ModuleNotFoundError as exc:
    if exc.name != "hermes_yaml":
        raise
    _parser = import_module("yaml")

safe_load = _parser.safe_load
YAMLError = _parser.YAMLError
