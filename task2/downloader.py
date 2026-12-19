"""Crash-safe HTTP downloader for Python 3.10+, macOS/Linux."""
from __future__ import annotations

import argparse
import http.client
import os
from pathlib import Path
from typing import Any, BinaryIO
import urllib.parse
import urllib.request

from download_http import ResponsePlan, open_response, validate_response
from download_state import Checkpoint, DownloadBusyError, DownloadError
from download_storage import DownloadStore


CHUNK_SIZE = 256 * 1024


def _copy_response(response: Any, stream: BinaryIO, store: DownloadStore,
                   state: Checkpoint, plan: ResponsePlan) -> Checkpoint:
    start, received = state.offset, 0
    stream.seek(start)
    while True:
        block = response.read(CHUNK_SIZE)
        if not block:
            break
        if plan.expected is not None and received + len(block) > plan.expected:
            raise DownloadError("Response exceeds declared range")
        stream.write(block)
        received += len(block)
        state = state.advance(offset=start + received)
        store.checkpoint(stream, state)
    if plan.expected is not None and received != plan.expected:
        raise DownloadError(
            f"Truncated response: expected {plan.expected}, received {received}")
    if state.total is None or state.offset == state.total:
        state = state.advance(total=state.offset, complete=True)
        store.checkpoint(stream, state)
    return state


def _download_locked(url: str, store: DownloadStore) -> Path:
    state = store.recover(url)
    if state.complete:
        store.publish()
        return store.target
    if state.offset and not state.etag:
        state = store.reset(url)

    restarts = 0
    while True:
        with open_response(url, state) as response:
            plan = validate_response(response, state)
            if plan.action == "restart":
                # Bounded fallback: broken servers must not cause endless requests.
                if restarts >= 1:
                    raise DownloadError("Server repeatedly rejected safe recovery")
                restarts += 1
                state = store.reset(url)
                continue
            if plan.action == "complete":
                state = state.advance(total=plan.total, complete=True)
                store.save(state)
            else:
                if plan.action == "replace":
                    state = store.reset(url)
                state = state.advance(total=plan.total, etag=plan.etag,
                                      final_url=plan.final_url)
                store.save(state)
                with store.part.open("r+b") as stream:
                    state = _copy_response(response, stream, store, state, plan)
            if state.complete:
                store.publish()
                return store.target


def download(url: str, save_path: str | os.PathLike[str]) -> Path:
    """Download HTTP(S), preserving durable progress for a later identical call.

    Network/protocol/disk errors propagate. Success atomically replaces the target.
    See README for filesystem and server prerequisites.
    """
    if not isinstance(url, str):
        raise ValueError("Only HTTP and HTTPS URLs are supported")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("A valid HTTP or HTTPS URL is required")
    target = Path(save_path).expanduser().absolute()
    store = DownloadStore(target)
    store.validate_paths()
    with store.locked():
        return _download_locked(url, store)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("save_path")
    args = parser.parse_args()
    try:
        path = download(args.url, args.save_path)
    except (OSError, ValueError, DownloadError, http.client.HTTPException) as exc:
        parser.exit(1, f"Download failed (retry with the same arguments): {exc}\n")
    print(path)


if __name__ == "__main__":
    main()
