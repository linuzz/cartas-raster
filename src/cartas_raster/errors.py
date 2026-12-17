class CartasRasterError(Exception):
    """Base error for the pipeline."""


class SourceLayoutError(CartasRasterError):
    """The DHN site no longer matches what the scraper understands.

    Callers must not publish a catalogue when this is raised: an empty or
    partial publish would look like every chart had been withdrawn.
    """


class SourceUnavailableError(CartasRasterError):
    """The DHN host did not answer in a way that is safe to keep scanning.

    Distinct from a layout change: the catalogue already published stays as it
    is, charts are not marked missing, and the run stops instead of issuing
    more requests.
    """
