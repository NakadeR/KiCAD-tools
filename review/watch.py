"""Observe saved project files and the open editor independently of rendering."""

from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from . import drawing
from .connection import Connection, Probe
from .gtk import GLib, background
from .history import fingerprint
from .project import DRAWINGS, SETTINGS, Project


def signature(source):
    # Include optional files even when absent. KiCad replaces files on save.
    paths = set(source.files)
    paths.update(Path(source.stem + suffix) for suffix in DRAWINGS + SETTINGS)
    paths.update(map(Path, ("sym-lib-table", "fp-lib-table")))
    result = {}
    for name in paths:
        try:
            s = (source.root / name).lstat()
        except FileNotFoundError:
            continue
        result[name] = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    return result


@dataclass
class Observation:
    stamp: dict
    locks: tuple
    pending: bool = False
    update: tuple | None = None


def observe(source, path, known, pending, sheets):
    """Wait for two stable samples, then verify the full snapshot after export."""
    stamp = signature(source)
    result = Observation(stamp, source.locked_files())
    if known == stamp:
        return result
    if pending != stamp:
        try:
            source.verify_contents()
        except (OSError, ValueError):
            result.pending = True
        return result

    fresh = Project.read(path)
    if fresh.files != source.files:
        pages = drawing.load(fresh)
        if any(
            name not in pages or pages[name].source_file != file
            for name, file in sheets.items()
        ):
            raise ValueError(
                "図面の構成が変わりました。下書きを確認し、再読込してください。"
            )
        fresh.verify_contents()
        result.update = fresh, pages, fingerprint(fresh)
    if signature(source) != stamp:
        result.update = None
        result.pending = True
    return result


class ProjectWatch:
    """One disk worker and one serial IPC probe. Drop late replies on navigation."""

    def __init__(self, paused, disk_result, connection_result):
        self.paused = paused
        self.disk_result = disk_result
        self.connection_result = connection_result
        self.probe = Probe()
        self.connection_detail = ""
        self.source = None
        self.polling = self.probing = False
        self.timer = GLib.timeout_add(750, self.poll)

    def start(self, source, path, pages):
        self.source, self.path = source, path
        self.connection_detail = ""
        self.sheets = {name: page.source_file for name, page in pages.items()}
        self.known = self.pending = None
        self.retry = self.next_probe = 0
        self.poll()

    def close(self):
        self.source = None
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None

    def poll(self):
        if self.source is None or self.paused():
            return True
        if not self.polling and monotonic() >= self.retry:
            self.polling = True
            args = self.source, self.path, self.known, self.pending, self.sheets
            background(
                lambda: observe(*args), lambda r, e: self.observed(args[0], r, e)
            )
        if not self.probing and monotonic() >= self.next_probe:
            self.probing = True
            source = self.source
            background(
                lambda: self.probe.check(source),
                lambda result, error: self.probed(source, result, error),
            )
        return True

    def observed(self, source, result, error):
        self.polling = False
        if self.source is not source or self.paused():
            return
        if error:
            self.retry = monotonic() + 3
        elif result.pending:
            self.pending = result.stamp
        else:
            self.pending = None
            self.known = result.stamp
        self.disk_result(result, error)

    def probed(self, source, result, error):
        self.probing = False
        if self.source is source and not self.paused():
            self.next_probe = monotonic() + 4
            self.connection_detail = (
                type(error).__name__ if error else self.probe.detail
            )
            self.connection_result(Connection.ERROR if error else result)

    def refresh(self):
        self.next_probe = self.retry = 0
        self.poll()
