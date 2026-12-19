"""Durable file operations: lock, recover, checkpoint, and publish."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
from typing import BinaryIO, Iterator

from download_state import Checkpoint, DownloadBusyError, InvalidCheckpoint


def sync_file(stream: BinaryIO) -> None:
    stream.flush()
    os.fsync(stream.fileno())


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_json(path: Path, value: dict) -> None:
    temporary = Path(str(path) + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True)
        sync_file(stream)
    os.replace(temporary, path)
    sync_directory(path.parent)


class DownloadStore:
    def __init__(self, target: Path):
        self.target = target
        self.workspace = target.parent / (target.name + ".download")
        self.part = self.workspace / "data.part"
        self.meta = self.workspace / "state.json"
        self.lock_path = self.workspace / "lock"

    def validate_paths(self) -> None:
        if self.workspace.is_symlink() or (
                self.workspace.exists() and not self.workspace.is_dir()):
            raise ValueError(f"State workspace must be a directory: {self.workspace}")
        if not self.target.parent.is_dir():
            raise FileNotFoundError(f"Destination directory does not exist: {self.target.parent}")
        # Reject these before creating/truncating artifacts, including symlinks
        # that could redirect temporary-file writes into unrelated files.
        paths = (self.target, self.part, self.meta, self.lock_path,
                 Path(str(self.meta) + ".tmp"))
        for path in paths:
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"Download path must be a regular file: {path}")

    @contextmanager
    def locked(self) -> Iterator[None]:
        # Isolate artifacts: outputs named "file" and "file.part" must not share data.
        try:
            self.workspace.mkdir(mode=0o700)
        except FileExistsError:
            if self.workspace.is_symlink() or not self.workspace.is_dir():
                raise ValueError(f"Invalid state workspace: {self.workspace}")
        else:
            sync_directory(self.target.parent)
        # Never unlink: competing locks must keep using the same inode.
        with self.lock_path.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DownloadBusyError(f"Download already in progress: {self.target}") from exc
            yield

    def save(self, state: Checkpoint) -> None:
        atomic_write_json(self.meta, state.to_dict())

    def reset(self, url: str) -> Checkpoint:
        # Invalidate metadata durably BEFORE truncating old data.
        self.meta.unlink(missing_ok=True)
        sync_directory(self.meta.parent)
        with self.part.open("wb") as stream:
            sync_file(stream)
        sync_directory(self.part.parent)
        state = Checkpoint(url=url)
        self.save(state)
        return state

    def recover(self, url: str) -> Checkpoint:
        try:
            value = json.loads(self.meta.read_text(encoding="utf-8"))
            state = Checkpoint.from_dict(value, url)
            size = self.part.stat().st_size
        except (FileNotFoundError, InvalidCheckpoint, json.JSONDecodeError, UnicodeDecodeError):
            return self.reset(url)
        # Permission errors, EIO, etc. propagate; they are NOT evidence of corruption.
        if size < state.offset:
            return self.reset(url)
        if size > state.offset:
            with self.part.open("r+b") as stream:
                stream.truncate(state.offset)
                sync_file(stream)
        return state

    def checkpoint(self, stream: BinaryIO, state: Checkpoint) -> None:
        # This ordering is the central crash-safety invariant.
        sync_file(stream)
        self.save(state)

    def publish(self) -> None:
        os.replace(self.part, self.target)
        sync_directory(self.target.parent)
        self.meta.unlink(missing_ok=True)
        Path(str(self.meta) + ".tmp").unlink(missing_ok=True)
        sync_directory(self.target.parent)
