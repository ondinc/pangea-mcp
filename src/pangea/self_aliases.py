"""Client-side slug format validation for `<slug>.pangea.host` aliases."""

import re

from .config import Fault

SUFFIX = ".pangea.host"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


def validate_slug(slug: str, *, allowed_prefixes: tuple[str, ...] = ()) -> str:
    """Validate lowercase alias syntax (3-40 chars); server enforces reserved names."""
    del allowed_prefixes
    if isinstance(slug, str) and slug.endswith(SUFFIX):
        slug = slug[: -len(SUFFIX)]
    if not isinstance(slug, str) or not 3 <= len(slug) <= 40 or not _SLUG_RE.fullmatch(slug):
        raise Fault(
            422,
            "INVALID_ALIAS",
            "Use an available lowercase alias (3-40 characters, letters, digits and hyphens)",
        )
    return slug
