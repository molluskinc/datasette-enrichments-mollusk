"""Datasette's entry point for this plugin (see pyproject.toml).

Kept apart from the package's __init__ so that registration does not depend on import order. Importing
datasette_enrichments_mollusk first imports Datasette, which loads its plugins' entry points while this package is
still half imported; an entry point at the package itself would then be registered before its hook existed, and the
enrichments would be missing. This module imports nothing from the package at import time, so it is complete
whenever Datasette loads it.
"""

from datasette import hookimpl


@hookimpl
def register_enrichments(datasette):
    from . import MolluskGeocodeEnrichment, MolluskReverseGeocodeEnrichment

    return [MolluskGeocodeEnrichment(), MolluskReverseGeocodeEnrichment()]
