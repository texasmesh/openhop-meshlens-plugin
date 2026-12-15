"""meshkit: shared helpers for openHop Repeater plugins.

Vendored into each plugin at ``<plugin_pkg>/_vendor/meshkit/`` (scripts/vendor_into.py),
so every module here imports its siblings relatively. Nothing heavy is imported here:
``import meshkit`` must stay cheap and must not pull in openhop_core.
"""

__version__ = "0.2.0"
