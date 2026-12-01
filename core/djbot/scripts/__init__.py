from .base import Field, Script, ValidationError, parse_form
from .builtin import BUILTIN
from .extra import EXTRA

REGISTRY: dict[str, type[Script]] = {cls.id: cls for cls in BUILTIN + EXTRA}

__all__ = ["Field", "Script", "ValidationError", "parse_form", "REGISTRY"]
