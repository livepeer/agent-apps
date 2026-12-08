"""Allowlisted output prefixes advertised to the client-side uploader."""

DEFAULT_OUTPUT_PREFIX = "tool-outputs"

# Object prefixes a tool may ask for (the tool's ``output_prefix`` response
# key). Allowlisted, never free-form: the prefix decides which bucket lifecycle
# rule deletes the object, and a caller-influenced path must not reach an
# object name. `ingest/tool-edit` is for intermediate media artifacts.
ALLOWED_OUTPUT_PREFIXES = frozenset({DEFAULT_OUTPUT_PREFIX, "ingest/tool-edit"})


def resolve_output_prefix(requested: object) -> str:
    """The allowlisted prefix a tool asked for, else the default."""
    if isinstance(requested, str) and requested in ALLOWED_OUTPUT_PREFIXES:
        return requested
    return DEFAULT_OUTPUT_PREFIX
