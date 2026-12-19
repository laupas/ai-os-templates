from typing import Any

from pydantic import BaseModel


class GraphResponse(BaseModel):
    """One answer of Graph that was not an error. `data` is the parsed JSON, `text` the
    body of any other textual answer; a binary body is only described by its type and
    size."""

    status: int
    content_type: str = ""
    size: int = 0
    data: Any = None
    text: str | None = None
    location: str | None = None
