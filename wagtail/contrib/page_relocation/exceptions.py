"""
Exceptions raised by the page relocation workflow.
"""


class RelocationError(Exception):
    """Base class for all relocation failures."""


class RelocationValidationError(RelocationError):
    """
    Raised when a relocation batch cannot be validated.

    ``errors`` is a list of human-readable reasons; each entry is a tuple of
    ``(section_page_id_or_None, message)`` so that failures can be attributed to
    individual sections (or to the batch as a whole).
    """

    def __init__(self, errors):
        if isinstance(errors, str):
            errors = [(None, errors)]
        self.errors = list(errors)
        super().__init__("; ".join(message for _page_id, message in self.errors))


class RelocationPreviewExpired(RelocationError):
    """
    Raised at execution time when the confirmed preview no longer matches the
    current tree, routing or redirect state.
    """


class RelocationConflict(RelocationError):
    """Raised when another in-flight batch already claims the same position."""


class RelocationPermissionDenied(RelocationError):
    """Raised when the operator has lost the right to move one of the sections."""
