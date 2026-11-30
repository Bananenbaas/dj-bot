from .base import Field, Script, ValidationError, parse_form
from .builtin import BUILTIN

REGISTRY: dict[str, type[Script]] = {cls.id: cls for cls in BUILTIN}

__all__ = ["Field", "Script", "ValidationError", "parse_form", "REGISTRY"]
