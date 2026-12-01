"""Client-side template constants and source allow checks."""

from .config import Fault

EXECUTION = "execution-v1"
DEFAULT = "dockerfile-http-v1"
HTTP = "dockerfile-http-v1"

TEMPLATES = {
    EXECUTION: {"directory": None},
    HTTP: {"directory": "generic-http"},
}


def definition(template: str) -> dict:
    """Return template metadata or raise Fault for unknown template names."""
    if template not in TEMPLATES:
        raise Fault(422, "INVALID_TEMPLATE", f"Unknown template: {template}")
    return TEMPLATES[template]


def source_allowed(name: str, template: str = DEFAULT) -> bool:
    """Return whether source snapshot uploads are enabled for a template."""
    definition(template)
    return template != EXECUTION
