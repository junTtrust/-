"""Local, deterministic HTTP and crash-recovery tests; no internet required."""
import contextlib
import http.client
import io
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError

import downloader as dl
from download_http import build_request
import download_storage as storage


DATA = bytes(range(256)) * 8192 + b"final bytes"
NEW_DATA = b"new version\n" + DATA[::-1]
MEMORY_TRANSPORT = os.environ.get("TASK2_TEST_TRANSPORT") == "memory"


class MemorySocket:
    """Serialize/parse actual HTTP messages, without opening a network socket."""
    def __init__(self, incoming):
        self.incoming = io.BytesIO(incoming)
        self.outgoing = bytearray()

    def makefile(self, *args, **kwargs):
        return self.incoming

    def sendall(self, data):
        self.outgoing.extend(data)

    def shutdown(self, *args):
        pass

    def close(self):
        pass


class Fixture:
    def __init__(self):
        self.data = DATA
        self.etag = '"version-1"'
        self.mode = "normal"
        self.requests = []
        self.guard = threading.Lock()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                with fixture.guard:
                    fixture.requests.append(dict(self.headers))
                    mode, data, etag = fixture.mode, fixture.data, fixture.etag
                supplied_range = self.headers.get("Range")
                start = int(supplied_range.split("=")[1].split("-")[0]) if supplied_range else 0
                matches = self.headers.get("If-Range") == etag
                if mode == "error":
                    self.send_error(503)
                    return
                if mode == "unexpected206":
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-{len(data)-1}/{len(data)}")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self._send(data)
                    return
                if supplied_range and (start >= len(data) or mode in ("bad416", "malformed416")):
                    self.send_response(416)
                    self.send_header("Content-Range",
                                     "invalid" if mode == "malformed416" else f"bytes */{len(data)}")
                    if etag:
                        self.send_header("ETag", '"wrong"' if mode == "bad416" else etag)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                partial = bool(supplied_range and matches and mode != "ignore")
                end = len(data) - 1
                if partial and mode == "bounded":
                    end = min(start + dl.CHUNK_SIZE - 1, end)
                body = data[start:end+1] if partial else data
                self.send_response(206 if partial else 200)
                if partial:
                    actual_start = start + 1 if mode == "bad_start" else start
                    actual_total = len(data) + 1 if mode == "bad_total" else len(data)
                    self.send_header("Content-Range",
                                     f"bytes {actual_start}-{end}/{actual_total}")
                if mode == "bad_etag" and partial:
                    etag = '"wrong"'
                if etag:
                    self.send_header("ETag", etag)
                if mode == "encoded":
                    self.send_header("Content-Encoding", "gzip")
                if mode == "chunked" or mode == "broken_chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                elif mode != "no_length":
                    size = len(body) + 1 if mode == "bad_length" and partial else len(body)
                    self.send_header("Content-Length", str(size))
                    if mode == "duplicate_length":
                        self.send_header("Content-Length", str(size))
                else:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if mode == "chunked" or mode == "broken_chunked":
                    self._send(b"%x\r\n" % len(body) + body + b"\r\n")
                    if mode == "chunked":
                        self._send(b"0\r\n\r\n")
                    else:
                        self._disconnect()
                elif mode == "drop":
                    self._send(body[:dl.CHUNK_SIZE * 2 + 137])
                    self._disconnect()
                elif mode == "slow":
                    for n in range(0, len(body), 16384):
                        if not self._send(body[n:n+16384]):
                            break
                        time.sleep(0.01)
                else:
                    self._send(body)

            def _send(self, data):
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False

            def _disconnect(self):
                self.close_connection = True
                with contextlib.suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

        if MEMORY_TRANSPORT:
            self.url = "http://fixture.invalid/file"

            def memory_open(url, state):
                request = build_request(url, state)
                headers = "".join(f"{key.title()}: {value}\r\n"
                                  for key, value in request.header_items())
                connection = MemorySocket(
                    f"GET /file HTTP/1.1\r\n{headers}Connection: close\r\n\r\n".encode())
                Handler(connection, ("127.0.0.1", 1), None)
                response = http.client.HTTPResponse(MemorySocket(bytes(connection.outgoing)))
                response.begin()
                response.url = request.full_url
                if response.status >= 400 and response.status != 416:
                    response.close()
                    raise HTTPError(
                        request.full_url, response.status, response.reason,
                        response.headers, None)
                return response

            self.opener_patch = mock.patch.object(dl, "open_response",
                                                 side_effect=memory_open)
            self.opener_patch.start()
            return
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/file"

    def close(self):
        if MEMORY_TRANSPORT:
            self.opener_patch.stop()
            return
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def seed(self, path, offset, *, total=None, complete=False, etag=None):
        store = dl.DownloadStore(path)
        store.workspace.mkdir(exist_ok=True)
        store.part.write_bytes(self.data[:offset])
        state = dict(version=1, url=self.url, final_url=self.url,
                     etag=self.etag if etag is None else etag,
                     total=len(self.data) if total is None else total,
                     offset=offset, complete=complete)
        store.meta.write_text(json.dumps(state))
        return state


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.target = Path(self.temp.name) / "result.bin"
        self.fixture = Fixture()
        self.store = dl.DownloadStore(self.target)
        self.part, self.meta = self.store.part, self.store.meta

    def tearDown(self):
        self.fixture.close()
        self.temp.cleanup()

    def assert_success(self, expected=None):
        self.assertEqual(self.target.read_bytes(),
                         self.fixture.data if expected is None else expected)
        self.assertFalse(self.part.exists())
        self.assertFalse(self.meta.exists())

    def test_fresh_download(self):
        result = dl.download(self.fixture.url, self.target)
        self.assertEqual(result, self.target)
        self.assert_success()
        self.assertNotIn("Range", self.fixture.requests[0])

    def test_empty_file(self):
        self.fixture.data = b""
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_network_drop_then_resume(self):
        self.target.write_bytes(b"existing file")
        self.fixture.mode = "drop"
        with self.assertRaises((dl.DownloadError, OSError, http.client.HTTPException)):
            dl.download(self.fixture.url, self.target)
        self.assertEqual(self.target.read_bytes(), b"existing file")
        meta = json.loads(self.meta.read_text())
        self.assertGreater(meta["offset"], 0)
        self.fixture.mode = "normal"
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f'bytes={meta["offset"]}-')
        self.assertEqual(self.fixture.requests[-1]["If-Range"], '"version-1"')

    @unittest.skipIf(MEMORY_TRANSPORT, "Requires real localhost HTTP transport")
    def test_process_sigkill_and_concurrent_writer(self):
        self.fixture.mode = "slow"
        command = [sys.executable, str(Path(dl.__file__)), self.fixture.url, str(self.target)]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            offset = 0
            while time.monotonic() < deadline:
                with contextlib.suppress(OSError, ValueError):
                    offset = json.loads(
                        self.meta.read_text())["offset"]
                if offset > 0:
                    break
                if proc.poll() is not None:
                    self.fail(f"Downloader exited early: {proc.communicate()}")
                time.sleep(0.005)
            self.assertGreater(offset, 0, "No durable checkpoint created")
            with self.assertRaises(dl.DownloadBusyError):
                dl.download(self.fixture.url, self.target)
            os.kill(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)
        committed = json.loads(self.meta.read_text())["offset"]
        self.assertFalse(self.target.exists())
        self.fixture.mode = "normal"
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={committed}-")

    def test_changed_resource_restarts_instead_of_appending(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.data = NEW_DATA
        self.fixture.etag = '"version-2"'
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_server_ignores_range(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.mode = "ignore"
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_missing_or_weak_validator_restarts(self):
        for etag in (None, 'W/"weak"'):
            with self.subTest(etag=etag):
                self.fixture.etag = etag
                self.fixture.mode = "drop"
                with self.assertRaises(dl.DownloadError):
                    dl.download(self.fixture.url, self.target)
                self.fixture.mode = "normal"
                dl.download(self.fixture.url, self.target)
                self.assertNotIn("Range", self.fixture.requests[-1])
                self.assert_success()

    def test_bad_partial_responses_do_not_publish(self):
        for mode in ("bad_start", "bad_total", "bad_etag", "bad_length"):
            with self.subTest(mode=mode):
                self.fixture.mode = mode
                self.fixture.seed(self.target, dl.CHUNK_SIZE)
                self.target.write_bytes(b"previous version")
                with self.assertRaises(dl.DownloadError):
                    dl.download(self.fixture.url, self.target)
                self.assertEqual(self.target.read_bytes(), b"previous version")

    def test_416_confirms_already_received_file(self):
        self.fixture.seed(self.target, len(DATA))
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_complete_checkpoint_publishes_without_network(self):
        self.fixture.seed(self.target, len(DATA), complete=True)
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests, [])

    def test_uncommitted_tail_is_discarded(self):
        offset = dl.CHUNK_SIZE
        self.fixture.seed(self.target, offset)
        with self.part.open("ab") as stream:
            stream.write(b"uncommitted garbage")
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={offset}-")

    def test_metadata_larger_than_file_restarts(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.part.write_bytes(b"short")
        dl.download(self.fixture.url, self.target)
        self.assertNotIn("Range", self.fixture.requests[-1])
        self.assert_success()

    def test_corrupt_metadata_restarts(self):
        self.store.workspace.mkdir()
        self.part.write_bytes(b"garbage")
        self.meta.write_text("{broken")
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_same_destination_different_url_restarts(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        dl.download(self.fixture.url + "?other=1", self.target)
        self.assertNotIn("Range", self.fixture.requests[-1])
        self.assert_success()

    def test_multiple_partial_responses(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.mode = "bounded"
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertGreater(len(self.fixture.requests), 2)

    def test_chunked_response(self):
        self.fixture.mode = "chunked"
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_close_delimited_full_response_is_rejected(self):
        self.fixture.mode = "no_length"
        with self.assertRaises(dl.DownloadError):
            dl.download(self.fixture.url, self.target)
        self.assertFalse(self.target.exists())

    def test_broken_chunked_is_not_published(self):
        self.fixture.mode = "broken_chunked"
        with self.assertRaises((dl.DownloadError, http.client.HTTPException)):
            dl.download(self.fixture.url, self.target)
        self.assertFalse(self.target.exists())

    def test_unexpected_full_response_headers_rejected(self):
        for mode in ("encoded", "duplicate_length", "unexpected206"):
            with self.subTest(mode=mode):
                self.fixture.mode = mode
                with self.assertRaises(dl.DownloadError):
                    dl.download(self.fixture.url, self.target)
                self.assertFalse(self.target.exists())

    def test_http_error_keeps_checkpoint(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.mode = "error"
        with self.assertRaises(OSError):
            dl.download(self.fixture.url, self.target)
        self.fixture.mode = "normal"
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={dl.CHUNK_SIZE}-")

    def test_crash_after_data_sync_before_metadata_replace(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        real_save = dl.DownloadStore.save

        def fail_new_checkpoint(store, state):
            if state.offset > dl.CHUNK_SIZE:
                raise OSError("simulated interruption before metadata commit")
            real_save(store, state)

        with mock.patch.object(dl.DownloadStore, "save", autospec=True,
                               side_effect=fail_new_checkpoint):
            with self.assertRaises(OSError):
                dl.download(self.fixture.url, self.target)
        self.assertGreater(self.part.stat().st_size, dl.CHUNK_SIZE)
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={dl.CHUNK_SIZE}-")

    def test_crash_before_publish_recovers_without_network(self):
        with mock.patch.object(dl.DownloadStore, "publish", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                dl.download(self.fixture.url, self.target)
        count = len(self.fixture.requests)
        self.assertFalse(self.target.exists())
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(len(self.fixture.requests), count)

    def test_invalid_scheme_or_missing_parent(self):
        with self.assertRaises(ValueError):
            dl.download("file:///tmp/x", self.target)
        with self.assertRaises(FileNotFoundError):
            dl.download(self.fixture.url, self.target / "missing" / "file")

    def test_unknown_original_length_can_resume(self):
        state = self.fixture.seed(self.target, dl.CHUNK_SIZE)
        state["total"] = None
        self.meta.write_text(json.dumps(state))
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_unknown_length_416_confirms_completion(self):
        state = self.fixture.seed(self.target, len(DATA))
        state["total"] = None
        self.meta.write_text(json.dumps(state))
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_file_sync_failure_does_not_advance_metadata(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        with mock.patch.object(dl.os, "fsync", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                dl.download(self.fixture.url, self.target)
        state = json.loads(self.meta.read_text())
        self.assertEqual(state["offset"], dl.CHUNK_SIZE)
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_sigkill_with_in_memory_response(self):
        # Real process, real durable files and flock; only HTTP transport is stubbed.
        script = r'''
import sys, time
from email.message import Message
import downloader as dl
url, target = sys.argv[1:]
data = bytes(range(256)) * 8192 + b"final bytes"
class Response:
    status = 200
    headers = Message()
    headers["Content-Length"] = str(len(data))
    headers["ETag"] = '"version-1"'
    position = 0
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def geturl(self): return url
    def read(self, size):
        time.sleep(0.02)
        block = data[self.position:self.position + min(size, 16384)]
        self.position += len(block)
        return block
dl.open_response = lambda *args, **kwargs: Response()
dl.download(url, target)
'''
        proc = subprocess.Popen(
            [sys.executable, "-c", script, self.fixture.url, str(self.target)],
            cwd=Path(dl.__file__).parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            offset = 0
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with contextlib.suppress(OSError, ValueError):
                    offset = json.loads(
                        self.meta.read_text())["offset"]
                if offset:
                    break
                if proc.poll() is not None:
                    self.fail(f"Child exited: {proc.communicate()}")
                time.sleep(0.005)
            self.assertGreater(offset, 0)
            with self.assertRaises(dl.DownloadBusyError):
                dl.download(self.fixture.url, self.target)
            proc.kill()
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)
        committed = json.loads(self.meta.read_text())["offset"]
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={committed}-")

    def test_remote_shrinks_416_restarts_from_zero(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.data = b"new smaller file"
        self.fixture.etag = '"version-2"'
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertIn("Range", self.fixture.requests[0])
        self.assertNotIn("Range", self.fixture.requests[-1])

    def test_nonmatching_416_does_not_mean_success(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.fixture.mode = "bad416"
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertNotIn("Range", self.fixture.requests[-1])

    def test_malformed_416_preserves_progress(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        previous_meta, previous_data = self.meta.read_bytes(), self.part.read_bytes()
        self.fixture.mode = "malformed416"
        with self.assertRaises(dl.DownloadError):
            dl.download(self.fixture.url, self.target)
        self.assertEqual(self.meta.read_bytes(), previous_meta)
        self.assertEqual(self.part.read_bytes(), previous_data)
        self.fixture.mode = "normal"
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_metadata_io_errors_preserve_progress(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        previous_meta, previous_data = self.meta.read_bytes(), self.part.read_bytes()
        for error in (PermissionError("permission denied"), OSError(errno.EIO, "I/O error")):
            with self.subTest(error=error):
                with mock.patch.object(Path, "read_text", side_effect=error):
                    with self.assertRaises(OSError):
                        dl.download(self.fixture.url, self.target)
                self.assertEqual(self.meta.read_bytes(), previous_meta)
                self.assertEqual(self.part.read_bytes(), previous_data)
        self.assertEqual(self.fixture.requests, [])
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_data_sync_failure_keeps_last_committed_offset(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        previous_meta = json.loads(self.meta.read_text())
        sync_file = storage.sync_file

        def fail_data_sync(stream):
            if Path(stream.name) == self.part:
                stream.flush()
                raise OSError(errno.ENOSPC, "simulated full disk")
            sync_file(stream)

        with mock.patch.object(storage, "sync_file", side_effect=fail_data_sync):
            with self.assertRaises(OSError):
                dl.download(self.fixture.url, self.target)
        self.assertEqual(json.loads(self.meta.read_text()), previous_meta)
        self.assertGreater(self.part.stat().st_size, dl.CHUNK_SIZE)
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={dl.CHUNK_SIZE}-")

    def test_crash_after_target_rename_keeps_a_complete_target(self):
        real_replace = storage.os.replace

        def crash_after_rename(source, destination):
            real_replace(source, destination)
            if destination == self.target:
                raise OSError("simulated crash after target rename")

        with mock.patch.object(storage.os, "replace", side_effect=crash_after_rename):
            with self.assertRaises(OSError):
                dl.download(self.fixture.url, self.target)
        self.assertEqual(self.target.read_bytes(), DATA)
        # Conservative recovery: target identity was not checkpointed, so re-fetch.
        dl.download(self.fixture.url, self.target)
        self.assert_success()

    def test_target_and_sidecar_like_name_are_independent(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        second = self.target.with_name(self.target.name + ".part")
        dl.download(self.fixture.url, second)
        self.assertEqual(second.read_bytes(), DATA)
        self.assertEqual(self.part.read_bytes(), DATA[:dl.CHUNK_SIZE])
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(second.read_bytes(), DATA)

    def test_directory_or_symlink_destination_rejected_before_download(self):
        self.target.mkdir()
        with self.assertRaises(ValueError):
            dl.download(self.fixture.url, self.target)
        self.target.rmdir()
        original = self.target.with_name("original.bin")
        original.write_bytes(b"keep me")
        self.target.symlink_to(original)
        with self.assertRaises(ValueError):
            dl.download(self.fixture.url, self.target)
        self.assertEqual(original.read_bytes(), b"keep me")
        self.assertEqual(self.fixture.requests, [])
        self.assertFalse(self.store.workspace.exists())

    def test_symlink_part_is_not_followed(self):
        self.store.workspace.mkdir()
        original = self.target.with_name("original.bin")
        original.write_bytes(b"keep me")
        self.part.symlink_to(original)
        with self.assertRaises(ValueError):
            dl.download(self.fixture.url, self.target)
        self.assertEqual(original.read_bytes(), b"keep me")
        self.assertEqual(self.fixture.requests, [])

    def test_invalid_utf8_metadata_restarts(self):
        self.fixture.seed(self.target, dl.CHUNK_SIZE)
        self.meta.write_bytes(b"\xff\xfe")
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertNotIn("Range", self.fixture.requests[-1])

    def test_read_timeout_preserves_committed_progress(self):
        self.target.write_bytes(b"existing target")
        real_open = dl.open_response

        def timeout_after_one_block(url, state):
            response = real_open(url, state)
            real_read = response.read
            reads = 0

            def read(size):
                nonlocal reads
                reads += 1
                if reads > 1:
                    raise TimeoutError("simulated read timeout")
                return real_read(size)

            response.read = read
            return response

        with mock.patch.object(dl, "open_response", side_effect=timeout_after_one_block):
            with self.assertRaises(TimeoutError):
                dl.download(self.fixture.url, self.target)
        self.assertEqual(self.target.read_bytes(), b"existing target")
        state = json.loads(self.meta.read_text())
        self.assertEqual(state["offset"], dl.CHUNK_SIZE)
        dl.download(self.fixture.url, self.target)
        self.assert_success()
        self.assertEqual(self.fixture.requests[-1]["Range"], f"bytes={dl.CHUNK_SIZE}-")


if __name__ == "__main__":
    unittest.main(verbosity=2)

