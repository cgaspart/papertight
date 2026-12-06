"""Renting GPUs for the OCR engines. A failed start says whose fault it was, because only the host's is a reason
to stop renting that host."""


class ImageUnavailable(RuntimeError):
    """The registry refused the engine image: every host would fail the same way, so no host is to blame."""


class UnclearFailure(RuntimeError):
    """A failed start that may be the host's or ours (the engine died, the image didn't download): the host is
    avoided only once another host has started."""
