"""HTTP request construction and response validation, without file mutations."""
from dataclasses import dataclass
import re
from typing import Any, Literal
import urllib.error
import urllib.request

from download_state import Checkpoint, DownloadError, strong_etag


TIMEOUT = 15
_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)\Z")
_UNSATISFIED = re.compile(r"bytes \*/([0-9]+)\Z")


@dataclass(frozen=True)
class ResponsePlan:
    action: Literal["replace", "append", "complete", "restart"]
    expected: int | None = None
    total: int | None = None
    etag: str | None = None
    final_url: str | None = None


def single_header(headers: Any, name: str) -> str | None:
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise DownloadError(f"Duplicate {name} header")
    return values[0] if values else None


def content_length(headers: Any) -> int | None:
    value = single_header(headers, "Content-Length")
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]+", value):
        raise DownloadError("Invalid Content-Length")
    return int(value)


def build_request(url: str, state: Checkpoint) -> urllib.request.Request:
    headers = {"Accept-Encoding": "identity"}
    if state.offset:
        headers.update(Range=f"bytes={state.offset}-", **{"If-Range": state.etag})
    return urllib.request.Request(url, headers=headers)


def open_response(url: str, state: Checkpoint) -> Any:
    try:
        return urllib.request.urlopen(build_request(url, state), timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:
            return exc
        exc.close()
        raise


def validate_response(response: Any, state: Checkpoint) -> ResponsePlan:
    """Pure decision: caller applies this only after all headers are validated."""
    status, headers = response.status, response.headers
    final_url = response.geturl()
    etag = strong_etag(single_header(headers, "ETag"))
    if status == 416:
        value = single_header(headers, "Content-Range") or ""
        match = _UNSATISFIED.fullmatch(value)
        if not state.offset or not match:
            raise DownloadError("Unexpected or malformed 416 response")
        total = int(match[1])
        if (total == state.offset and state.total in (None, total)
                and etag == state.etag and final_url == state.final_url):
            return ResponsePlan("complete", total=total)
        # Shrink/change, absent validators, or changed redirect: re-fetch from zero.
        # Never interpret a nonmatching 416 as successful completion.
        return ResponsePlan("restart")

    if status not in (200, 206):
        raise DownloadError(f"Unexpected HTTP status: {status}")
    encoding = single_header(headers, "Content-Encoding")
    if encoding and encoding.lower() != "identity":
        raise DownloadError("Encoded responses have unsafe byte offsets")
    transfer = single_header(headers, "Transfer-Encoding")
    length = content_length(headers)
    if transfer and length is not None:
        raise DownloadError("Ambiguous response framing")
    if transfer and transfer.lower() != "chunked":
        raise DownloadError("Unsupported Transfer-Encoding")

    if status == 200:
        if single_header(headers, "Content-Range") is not None:
            raise DownloadError("Unexpected Content-Range on a full response")
        if length is None and not transfer:
            raise DownloadError("Full response requires Content-Length or chunked framing")
        return ResponsePlan("replace", expected=length, total=length,
                            etag=etag, final_url=final_url)

    value = single_header(headers, "Content-Range") or ""
    match = _RANGE.fullmatch(value)
    if not state.offset or not match:
        raise DownloadError("Unexpected or malformed partial response")
    start, end, total = map(int, match.groups())
    if (start != state.offset or not start <= end < total
            or (state.total is not None and total != state.total)
            or not state.etag or etag != state.etag
            or final_url != state.final_url):
        raise DownloadError("Partial response does not match the checkpoint")
    expected = end - start + 1
    if length is not None and length != expected:
        raise DownloadError("Content-Length disagrees with Content-Range")
    return ResponsePlan("append", expected=expected, total=total,
                        etag=etag, final_url=final_url)
