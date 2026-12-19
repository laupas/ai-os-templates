import json
import os

from pydantic import BaseModel, Field


class GraphSettings(BaseModel):
    """The connector's settings: the manifest's defaults, then what is set on the
    connector (ai-os passes both as AIOS_CONNECTOR_SETTINGS)."""

    read_only: bool = False
    allow_beta: bool = True
    max_results: int = Field(default=25, ge=1)
    max_listed: int = Field(default=1000, ge=1)
    max_chars: int = Field(default=40000, ge=1000)

    @classmethod
    def from_environment(cls) -> "GraphSettings":
        return cls.model_validate(json.loads(os.environ.get("AIOS_CONNECTOR_SETTINGS") or "{}"))

    def wanted(self, limit: int | None) -> int:
        """How many items of a collection a call gives: `max_results` unless asked for
        more, and never more than `max_listed`."""
        return max(1, min(limit or self.max_results, self.max_listed))
