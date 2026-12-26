"""A cap on the Unity Editors running on this machine, and the queue that waits for room under it.

Live Editors are counted across the whole machine. Reservations are kept per `root` (the record is in its state
folder), so two configs with different roots do not see each other's launches that are still starting: for the
seconds until such an Editor shows in the process table, the two together can pass the cap.

Unity's Editor Software Terms allow a seat no more than 3 concurrent Editor instances on one computer, GUI and
batch mode together. `max_slots` caps worktrees on disk, not running Editors, so every Editor the tool starts
asks `Gate.hold` first.

What counts: every live Editor on the machine, the user's own GUI Editors too, plus every reservation a `upe`
process holds for an Editor it is starting or running. A reservation and the live Editor it started are one
Editor, not two: `in_use` pairs them by project path, else by the reserving process being the Editor's ancestor.

Why a reservation: an Editor shows in the process table only once the CLI or Python has started it, and the
CLI takes seconds before it does. Several `upe` processes asking at once would each see room. Admission reads
the process table and writes its reservation under one file lock, so the next asker sees it.

A reservation ends when its `with` block ends (the Editor has exited), when its process dies, or at its
`expires` time. `unity open` leaves its Editor running after the CLI returns: the reservation ends with the
call, and from then on the live Editor counts in its place.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Sequence

from .claims import file_lock, write_atomic

DEFAULT_LIMIT = 3  # the Editor Software Terms' cap per computer
POLL_S = 3.0  # how often a queued launch looks again
TELL_EVERY_S = 30.0  # how often a queued launch says it still waits
QUEUE_LIMIT_S = 4 * 3600.0  # a launch that waits longer is refused: something holds the Editors for hours
WAITER_STALE_S = 120.0  # a waiter that has not looked for this long is gone, even if its process lives
HOLD_MARGIN_S = 600.0  # a reservation outlives its launch's own time limit by this much, then expires
LOCK_WAIT_S = 60.0


class AdmissionError(Exception):
    pass


@dataclass(frozen=True)
class Proc:
    """A process named unity.exe. `path` and `command_line` are None when Windows would not give them."""
    pid: int
    parent: int
    name: str
    path: str | None = None
    command_line: str | None = None


@dataclass(frozen=True)
class Snapshot:
    table: tuple[tuple[int, int, str], ...]  # every process: (pid, parent pid, exe name)
    editors: tuple[Proc, ...]  # those `is_editor` counts


_WORKER = re.compile(r"-name\"?\s+\"?AssetImportWorker", re.IGNORECASE)
_PROJECT_PATH = re.compile(r"-projectpath\"?\s+(?:\"([^\"]+)\"|(\S+))", re.IGNORECASE)


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path.replace("/", "\\")))


def is_editor(proc: Proc, editor_exe: Path | str | None = None, cli_exe: Path | str | None = None) -> bool:
    """Whether a process is a Unity Editor instance.

    The `unity` CLI is also unity.exe, and Windows names are case-blind, so the name alone cannot tell them
    apart: the Editor is `<version>/Editor/Unity.exe`, the CLI `.../Unity/bin/unity.exe`. An Editor's Asset Import
    Workers are Editor/Unity.exe too, started by it with `-name AssetImportWorkerN`: they are part of that one
    instance. A unity.exe whose path Windows will not give is counted: the cap errs on the safe side."""
    if proc.name.lower() != "unity.exe":
        return False
    if proc.command_line and _WORKER.search(proc.command_line):
        return False
    if proc.path is None:
        return True  # nothing to tell it by
    path = _norm(proc.path)
    if cli_exe and path == _norm(str(cli_exe)):
        return False
    if editor_exe and path == _norm(str(editor_exe)):
        return True
    return ntpath.basename(path) == "unity.exe" and ntpath.basename(ntpath.dirname(path)) == "editor"


def project_of(command_line: str | None) -> str | None:
    match = _PROJECT_PATH.search(command_line or "")
    return _norm(match.group(1) or match.group(2)) if match else None


# Reading the machine (Windows) ------------------------------------------


def _details(pid: int) -> tuple[str | None, str | None]:
    """A process's full image path and command line, each None when unreadable."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None, None
    try:
        path = None
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(ctypes.c_void_p(handle), 0, buf, ctypes.byref(size)):
            path = buf.value

        class UnicodeString(ctypes.Structure):
            _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort), ("Buffer", ctypes.c_void_p)]

        ntdll = ctypes.WinDLL("ntdll")
        needed = ctypes.c_ulong(0)
        ntdll.NtQueryInformationProcess(ctypes.c_void_p(handle), 60, None, 0, ctypes.byref(needed))  # ProcessCommandLineInformation
        command = None
        if needed.value:
            raw = ctypes.create_string_buffer(needed.value)
            if ntdll.NtQueryInformationProcess(ctypes.c_void_p(handle), 60, raw, needed, ctypes.byref(needed)) == 0:
                text = UnicodeString.from_buffer(raw)
                if text.Buffer and text.Length:
                    command = ctypes.wstring_at(text.Buffer, text.Length // 2)
        return path, command
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def snapshot(editor_exe: Path | str | None = None, cli_exe: Path | str | None = None) -> Snapshot:
    """The live Editors now, and the process table to tell whose they are. Raises AdmissionError when Windows gives
    no process table: with no table no live Editor would count, the user's own included, and the cap would be off
    without a word. A table that was read always holds this process, so an empty one was not read."""
    from .editor import _process_table  # editor imports this module

    table = tuple(_process_table())
    if not table and sys.platform == "win32":
        raise AdmissionError("the process table could not be read, so the running Unity Editors cannot be counted "
                             "and no Editor is started; run the command again, and tell the user if it repeats")
    procs = []
    for pid, parent, name in table:
        if name.lower() != "unity.exe":
            continue
        path, command = _details(pid) if sys.platform == "win32" else (None, None)
        procs.append(Proc(pid, parent, name, path, command))
    return Snapshot(table, tuple(p for p in procs if is_editor(p, editor_exe, cli_exe)))


# The record --------------------------------------------------------------


@dataclass
class Entry:
    """A reservation (`expires` set) or a waiter (`seen` set), held by process `pid`."""
    id: str
    pid: int
    created: int | None
    project: str
    what: str
    since: float
    order: int = 0
    expires: float = 0.0
    seen: float = 0.0

    @classmethod
    def read(cls, raw) -> "Entry | None":
        try:
            entry = cls(**raw)
        except TypeError:
            return None
        return entry if isinstance(entry.pid, int) and isinstance(entry.id, str) else None


@dataclass
class State:
    reservations: list[Entry] = field(default_factory=list)
    waiting: list[Entry] = field(default_factory=list)
    next: int = 1

    @classmethod
    def load(cls, path: Path, *, strict: bool = False) -> "State":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            if strict:
                raise
            return cls()  # none yet, or unreadable: live Editors still count, so the cap holds
        if not isinstance(raw, dict):
            if strict:
                raise ValueError("invalid Editor record")
            return cls()
        def entries(key):
            rows = raw.get(key, [])
            if strict and not isinstance(rows, list):
                raise ValueError("invalid Editor list")
            found = [e for e in (Entry.read(r) for r in rows or [] if isinstance(r, dict)) if e]
            if strict and (len(found) != len(rows) or any(type(e.pid) is not int or not 0 < e.pid <= 0xffffffff
                                                         for e in found)):
                raise ValueError("invalid Editor entry")
            return found
        nxt = raw.get("next")
        return cls(entries("reservations"), entries("waiting"), nxt if isinstance(nxt, int) else 1)

    def save(self, path: Path) -> None:
        write_atomic(path, json.dumps({"reservations": [e.__dict__ for e in self.reservations],
                                       "waiting": [e.__dict__ for e in self.waiting], "next": self.next}, indent=2) + "\n")


def _descends(pid: int, ancestor: int, parents: dict[int, int], created: Callable[[int], int | None]) -> bool:
    """Whether `ancestor` started `pid`, directly or through its children. A process older than the parent it
    names is not its child: Windows gave a dead parent's id to a new process."""
    seen = set()
    while pid in parents and pid not in seen:
        seen.add(pid)
        parent = parents[pid]
        born, parent_born = created(pid), created(parent)
        if born is not None and parent_born is not None and born < parent_born:
            return False
        if parent == ancestor:
            return True
        pid = parent
    return False


def in_use(reservations: Sequence[Entry], snap: Snapshot, created: Callable[[int], int | None] = lambda pid: None) -> int:
    """Editors running or being started: each reservation, plus each live Editor no reservation accounts for."""
    unmatched = list(snap.editors)
    pending = []
    for entry in reservations:  # by project first: the surest pairing
        hit = next((e for e in unmatched if project_of(e.command_line) == _norm(entry.project)), None)
        if hit is None:
            pending.append(entry)
        else:
            unmatched.remove(hit)
    parents = {pid: parent for pid, parent, _ in snap.table}
    for entry in pending:
        hit = next((e for e in unmatched if _descends(e.pid, entry.pid, parents, created)), None)
        if hit is not None:
            unmatched.remove(hit)
    return len(reservations) + len(unmatched)


# The gate ----------------------------------------------------------------


def _alive(pid: int, created: int | None) -> bool:
    from .flow import process_alive  # flow imports editor, which imports this module

    return process_alive(pid, created)


def _created(pid: int) -> int | None:
    from .flow import process_created

    return process_created(pid)


class Gate:
    """Admits a Unity Editor launch only while fewer than `limit` Editors run or are being started; else queues it.
    A `limit` of 0 admits everything."""

    def __init__(
        self,
        state_dir: Path,
        limit: int = DEFAULT_LIMIT,
        *,
        editor_exe: Path | str | None = None,
        cli_exe: Path | str | None = None,
        scan: Callable[[], Snapshot] | None = None,
        alive: Callable[[int, int | None], bool] = _alive,
        created: Callable[[int], int | None] = _created,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        poll_s: float = POLL_S,
        queue_limit_s: float = QUEUE_LIMIT_S,
        on_wait: Callable[[dict | None], None] | None = None,
        pid: int | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.limit = limit
        self._scan = scan or (lambda: snapshot(editor_exe, cli_exe))
        self._alive, self._created = alive, created
        self._clock, self._sleep = clock, sleep
        self.poll_s, self.queue_limit_s = poll_s, queue_limit_s
        self.on_wait = on_wait
        self.pid = os.getpid() if pid is None else pid

    @property
    def path(self) -> Path:
        return self.state_dir / "editors.json"

    @property
    def lock(self) -> Path:
        return self.state_dir / "locks" / "editors.lock"

    @contextmanager
    def hold(self, project: Path | str, what: str, expected_s: float) -> Iterator[None]:
        """Wait for room for one Editor, keep it while the block runs, give it back after."""
        if self.limit <= 0:
            yield
            return
        ticket = self.admit(project, what, expected_s)
        try:
            yield
        finally:
            self.release(ticket)

    def _prune(self, state: State, now: float) -> None:
        state.reservations = [e for e in state.reservations if now < e.expires and self._alive(e.pid, e.created)]
        state.waiting = [e for e in state.waiting if now - e.seen < WAITER_STALE_S and self._alive(e.pid, e.created)]

    def admit(self, project: Path | str, what: str, expected_s: float) -> str:
        """Reserve room for one Editor, waiting in turn when there is none. Returns the reservation's id."""
        ticket, began = uuid.uuid4().hex, self._clock()
        mine = Entry(ticket, self.pid, self._created(self.pid), str(project), what, began)
        told: list[float] = []  # when `on_wait` was last told of the wait; empty if it never was
        try:
            return self._queue(mine, began, expected_s, told)
        except BaseException:  # Ctrl-C too: a waiter left behind would hold back the ones after it
            self.release(ticket)
            raise
        finally:
            # However the wait ended (room, a refusal, Ctrl-C), it is over: a job's record must not keep saying
            # `queued`. Outside the record's lock, which `on_wait` has no need of.
            if told and self.on_wait:
                self.on_wait(None)

    def _queue(self, mine: Entry, began: float, expected_s: float, told: list[float]) -> str:
        ticket, what = mine.id, mine.what
        while True:
            now = self._clock()
            with file_lock(self.lock, AdmissionError, timeout=LOCK_WAIT_S, what="the Editor admission record"):
                state = State.load(self.path)
                self._prune(state, now)
                queued = next((e for e in state.waiting if e.id == ticket), None)
                if queued is None:
                    mine.order, state.next = state.next, state.next + 1
                    queued = mine
                    state.waiting.append(mine)
                queued.seen = now
                ahead = sum(1 for e in state.waiting if e.order < queued.order)
                snap = self._scan()
                with_me = in_use([*state.reservations, mine], snap, self._created)
                # The ones ahead go first: each may need one more Editor.
                if with_me + ahead <= self.limit:
                    state.waiting.remove(queued)
                    mine.expires = now + expected_s + HOLD_MARGIN_S
                    state.reservations.append(mine)
                    state.save(self.path)
                    return ticket
                state.save(self.path)
                used = in_use(state.reservations, snap, self._created)
            if now - began > self.queue_limit_s:
                raise AdmissionError(
                    f"no room for a Unity Editor for {self.queue_limit_s / 3600:g} h: {used} of {self.limit} "
                    f"(max_concurrent_editors) in use; close an Editor (one this task opened with "
                    f"`upe editor open` counts: `upe editor close` ends it), or wait for a running one to end")
            if not told or now - told[0] >= TELL_EVERY_S:
                told[:] = [now]
                if self.on_wait:
                    self.on_wait({"what": what, "since": began, "waited_s": round(now - began),
                                  "in_use": used, "limit": self.limit, "ahead": ahead,
                                  "message": f"queued for a Unity Editor ({what}): {used} of {self.limit} in use "
                                             f"(max_concurrent_editors), {ahead} ahead; waited {now - began:.0f} s. "
                                             f"An Editor this task opened with `upe editor open` counts: "
                                             f"`upe editor close` ends it"})
            self._sleep(self.poll_s)

    def release(self, ticket: str) -> None:
        """Give the room back. If the record cannot be written, the reservation ends at its expiry instead."""
        try:
            self._forget(ticket)
        except (AdmissionError, OSError):
            pass

    def _forget(self, ticket: str) -> None:
        with file_lock(self.lock, AdmissionError, timeout=LOCK_WAIT_S, what="the Editor admission record"):
            state = State.load(self.path)
            state.reservations = [e for e in state.reservations if e.id != ticket]
            state.waiting = [e for e in state.waiting if e.id != ticket]
            state.save(self.path)

    def report(self) -> dict:
        """What `status` shows: the cap, the Editors running and reserved, and the launches waiting. Reads only.
        When the process table cannot be read, `in_use` and `running` are None and `error` says why: `status` still
        answers, and a launch would be refused."""
        state = State.load(self.path)
        self._prune(state, self._clock())
        waiting = [{"what": e.what, "project": e.project, "pid": e.pid} for e in
                   sorted(state.waiting, key=lambda e: e.order)]
        try:
            snap = self._scan()
        except AdmissionError as exc:
            return {"limit": self.limit, "in_use": None, "running": None, "reserved": len(state.reservations),
                    "waiting": waiting, "error": str(exc)}
        return {"limit": self.limit, "in_use": in_use(state.reservations, snap, self._created),
                "running": len(snap.editors), "reserved": len(state.reservations), "waiting": waiting}
