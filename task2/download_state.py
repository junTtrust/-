"""Validated, immutable download state shared by transport and storage."""
from dataclasses import asdict, dataclass, replace
from typing import Any


class DownloadError(Exception):
    """The response or saved state cannot safely be used."""


class DownloadBusyError(DownloadError):
    """Another cooperating process owns this target."""


class InvalidCheckpoint(ValueError):
    """Persisted metadata has an invalid schema or invariant."""


def strong_etag(value: object) -> str | None:
    if isinstance(value, str) and len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        if all(ord(c) == 0x21 or 0x23 <= ord(c) <= 0x7E
               or 0x80 <= ord(c) <= 0xFF for c in value[1:-1]):
            return value
    return None


@dataclass(frozen=True)
class Checkpoint:
    url: str
    final_url: str | None = None
    etag: str | None = None
    total: int | None = None
    offset: int = 0
    complete: bool = False
    version: int = 1

    def advance(self, **changes: Any) -> "Checkpoint":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: object, url: str) -> "Checkpoint":
        if not isinstance(value, dict):
            raise InvalidCheckpoint("Checkpoint must be an object")
        try:
            state = cls(**value)
        except TypeError as exc:
            raise InvalidCheckpoint("Invalid checkpoint fields") from exc
        valid = (
            type(state.version) is int and state.version == 1
            and state.url == url
            and type(state.offset) is int and state.offset >= 0
            and (state.total is None or (
                type(state.total) is int and state.total >= state.offset))
            and type(state.complete) is bool
            and (not state.complete or state.total == state.offset)
            and (state.final_url is None or isinstance(state.final_url, str))
            and (not state.offset or bool(state.final_url))
            and (state.etag is None or strong_etag(state.etag) == state.etag)
        )
        if not valid:
            raise InvalidCheckpoint("Invalid checkpoint invariants")
        return state
