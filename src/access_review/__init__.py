"""A repeatable access control review: who may do what, checked against a running app and its stored data."""

from importlib import metadata

try:
    VERSION = metadata.version("saas-access-control-review")
except metadata.PackageNotFoundError:  # running from a source folder that is not installed
    VERSION = "unknown"
