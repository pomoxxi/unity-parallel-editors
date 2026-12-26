"""Read a point-in-time view without taking UPE locks, running the judge or opening a worktree."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import admission, judge
from .flow import BASE_OWNER, CANDIDATE_OWNER, STATES, Flow, FlowError, _stamp_time, process_alive, process_created
from .workspace import SLOT, TASK_ID, WorkspaceError


def _cpu_times() -> tuple[int, int, int] | None:
    if sys.platform != "win32":
        return None
    idle, kernel, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return idle.value, kernel.value, user.value
    return None


def gpus() -> list[dict] | None:
    # A slot can contain its own executable. Never search the current directory or PATH.
    system = Path(os.environ.get("SystemRoot", "")) / "System32"
    if not system.is_absolute():
        return None
    try:
        result = subprocess.run(
            [str(system / "nvidia-smi.exe"), "--query-gpu=utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            cwd=system, capture_output=True, text=True, errors="replace", timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    devices = []
    for line in result.stdout.splitlines():
        values = [part.strip() for part in line.split(",")]
        if len(values) == 3:
            load, used, total = [int(v) if v.isdecimal() and len(v) < 10 else None for v in values]
            devices.append({"utilization_percent": load, "vram_used_mib": used, "vram_total_mib": total})
    return devices or None


def host() -> dict:
    before = _cpu_times()
    time.sleep(0.2)
    after = _cpu_times()
    cpu = None
    if before and after:
        # Windows includes idle time in kernel time.
        idle = after[0] - before[0]
        total = after[1] - before[1] + after[2] - before[2]
        if total > 0 and 0 <= idle <= total:
            cpu = round(100 * (total - idle) / total, 1)
    memory = judge.machine()
    known = memory.total_ram > 0 and 0 <= memory.free_ram <= memory.total_ram
    return {"cpu_percent": cpu, "ram_used_mib": (memory.total_ram - memory.free_ram) >> 20 if known else None,
            "ram_total_mib": memory.total_ram >> 20 if known else None, "gpus": gpus()}


def _tasks(flow: Flow, warnings: list[str]) -> list[dict]:
    records, broken = flow._task_records()
    try:
        declarations = judge.activities(flow.state_dir)
    except (OSError, ValueError):
        warnings.append("Activity declarations unavailable")
        declarations = {}
    rows = []
    for record in records:
        if not TASK_ID.fullmatch(record.task_id) or record.state not in STATES:
            broken.append(record.task_id)
        elif record.state != "finished":
            declaration = declarations.get(record.task_id)
            activity = declaration.get("activity") if isinstance(declaration, dict) else None
            rows.append({"task": record.task_id, "state": record.state,
                         "activity": activity if activity in judge.ACTIVITIES else None})
    if broken:
        warnings.append(f"Unreadable task records: {len(broken)}")
    return rows


def _job_order(job: str) -> tuple[str, int, str]:
    match = re.search(r"(\d{8}T\d{6})(?:-(\d+))?$", job)
    return (match[1], int(match[2] or 1), job) if match else ("", 0, job)


# A watch can see thousands of old results. Reuse just the exit code while size and write time match.
Completed = dict[str, tuple[int, int, int]]


def _jobs(flow: Flow, completed: Completed) -> tuple[dict, dict[int, str]]:
    live, stale, by_pid = [], [], {}
    results: Completed = {}
    unreadable = 0
    try:
        with os.scandir(flow.state_dir / "jobs") as entries:
            files = [entry for entry in entries if entry.name.lower().endswith(".json")]
    except FileNotFoundError:
        files = []
    for path in files:
        job = path.name[:-5]
        try:
            stat = path.stat()
            cached = completed.get(job)
            if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
                results[job] = cached
                continue
            record = flow.job_read(job)
            pid = record.get("pid")
            if record.get("state") in ("started", "running") and type(pid) is int and 0 < pid <= 0xffffffff:
                created = record.get("created")
                if created is not None and type(created) is not int:
                    unreadable += 1
                    continue
                if process_alive(pid, created):
                    stamp = _stamp_time(record.get("updated"))
                    live.append({"job": job, "state": record["state"], "updated": stamp.isoformat() if stamp else None})
                    by_pid[pid] = job
                    continue
                # Like Flow.job_state, allow for a normal exit between reading the record and checking the PID.
                # Keep the distinction between an actual exit 3 and a process that left no result.
                record = flow.job_read(job)
                if record.get("state") in ("started", "running"):
                    stale.append(job)
                    continue
            if record.get("state") == "done" and type(record.get("exit_code")) is int:
                results[job] = (stat.st_mtime_ns, stat.st_size, record["exit_code"])
            else:
                unreadable += 1
        except (FlowError, OSError, ValueError):
            unreadable += 1
    live.sort(key=lambda row: row["job"])
    stale.sort(key=_job_order, reverse=True)
    completed.clear()
    completed.update(results)
    failed = sum(code != 0 for _, _, code in results.values())
    return {"live": live, "stale_count": len(stale), "recent_stale": stale[:5],
            "done": len(results), "failed": failed, "unreadable": unreadable}, by_pid


def _slots(flow: Flow, counts: Counter | None, warnings: list[str]) -> list[dict] | None:
    try:
        slots = flow.workspaces.slots()
    except (WorkspaceError, OSError):
        warnings.append("Slot map unavailable")
        return None
    pools = {slot: pool for pool, names in flow.workspaces.slot_pools.items() for slot in names}
    rows = []
    for name in sorted(slots, key=lambda s: (len(s), s)):
        owner = slots[name]
        if owner is not None and not TASK_ID.fullmatch(owner.removeprefix(CANDIDATE_OWNER).removeprefix(BASE_OWNER)):
            warnings.append("Invalid slot owner")
            owner = "unknown"
        project = admission._norm(str(flow.workspaces.slots_dir / name))
        rows.append({"slot": name, "state": "parked" if owner is None else "busy", "owner": owner,
                     "pool": pools.get(name), "editors": counts[project] if counts is not None else None})
    return rows


def _editors(flow: Flow, jobs: dict[int, str], warnings: list[str]) -> tuple[dict, list | None, Counter | None]:
    gate = flow.editor_gate
    editors = {"limit": gate.limit, "running": None, "reserved": None, "in_use": None, "available": None}
    try:
        snap = admission.snapshot(flow.config.unity_editor, flow.config.unity_cli)
        editors["running"] = len(snap.editors)
        counts = Counter(admission.project_of(e.command_line) for e in snap.editors)
    except (admission.AdmissionError, OSError):
        warnings.append("Editor process list unavailable")
        snap = counts = None
    now = time.time()
    try:
        state = admission.State.load(gate.path, strict=True)
        gate._prune(state, now)  # Only the in-memory copy. Even an expired entry stays on disk.
        used = admission.in_use(state.reservations, snap, process_created) if snap is not None else None
        queue = []
        for ahead, entry in enumerate(sorted(state.waiting, key=lambda e: e.order)):
            slot = Path(entry.project)
            reason = "editor_admission"
            if gate.limit and snap is not None:
                needed = admission.in_use(state.reservations + [entry], snap, process_created)
                if needed > gate.limit:
                    reason = "editor_limit"
                elif needed + ahead > gate.limit:
                    reason = "earlier_launch"
            known_slot = slot.parent == flow.workspaces.slots_dir and SLOT.fullmatch(slot.name)
            queue.append({"job": jobs.get(entry.pid), "ahead": ahead, "waited_s": max(0, round(now - entry.since)),
                          "slot": slot.name if known_slot else None,
                          "operation": entry.what if entry.what in ("unity test", "unity open", "batch Editor") else None,
                          "reason": reason})
        editors.update(reserved=len(state.reservations), in_use=used,
                       available=max(0, gate.limit - used) if gate.limit and used is not None else None)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        warnings.append("Editor admission record unavailable")
        queue = None
    return editors, queue, counts


def snapshot(flow: Flow, completed: Completed | None = None) -> dict:
    warnings = []
    try:
        jobs, by_pid = _jobs(flow, completed if completed is not None else {})
    except OSError:
        warnings.append("Job records unavailable")
        jobs, by_pid = None, {}
    tasks = _tasks(flow, warnings)
    machine = host()
    editors, queue, counts = _editors(flow, by_pid, warnings)
    slots = _slots(flow, counts, warnings)
    return {"version": 1, "taken": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "host": machine, "editors": editors, "queue": queue, "tasks": tasks, "jobs": jobs,
            "slots": {"limit": flow.config.max_slots, "items": slots}, "warnings": warnings}


def render(data: dict) -> str:
    def show(value, unit=""):
        return "unavailable" if value is None else f"{value}{unit}"

    machine, editors, slots, jobs = data["host"], data["editors"], data["slots"], data["jobs"]
    lines = [f"UPE  {data['taken']}",
             f"CPU {show(machine['cpu_percent'], '%')}   RAM {show(machine['ram_used_mib'])}/{show(machine['ram_total_mib'])} MiB"]
    if not machine["gpus"]:
        lines.append("GPU unavailable")
    for index, gpu in enumerate(machine["gpus"] or []):
        lines.append(f"GPU {index} {show(gpu['utilization_percent'], '%')}   "
                     f"VRAM {show(gpu['vram_used_mib'])}/{show(gpu['vram_total_mib'])} MiB")
    capacity = (f"{show(editors['in_use'])}/{editors['limit']} in use   {show(editors['available'])} available"
                if editors["limit"] else "uncapped")
    lines.append(f"Editors {capacity}   "
                 f"{show(editors['running'])} running (includes your Editors)   {show(editors['reserved'])} reserved")
    queue = data["queue"]
    lines.append(f"Editor queue {len(queue) if queue is not None else 'unavailable'}")
    reasons = {"editor_limit": "Editor limit", "earlier_launch": "earlier launch", "editor_admission": "Editor admission"}
    for row in queue or []:
        lines.append(f"  {row['job'] or 'foreground or unknown'}  {row['operation'] or 'launch'}  {row['slot'] or '-'}  "
                     f"{reasons[row['reason']]}  {row['ahead']} ahead  {row['waited_s']}s")
    rows = slots["items"]
    lines.append(f"Slots {len(rows) if rows is not None else 'unavailable'}/{slots['limit'] or 'uncapped'} recorded")
    for row in rows or []:
        pool = f"  pool {row['pool']}" if row["pool"] else ""
        lines.append(f"  {row['slot']:<5} {row['state']:<7} {row['owner'] or '-':<24} matched Editors {show(row['editors'])}{pool}")
    lines.append(f"Tasks {len(data['tasks'])} unfinished")
    for task in data["tasks"]:
        lines.append(f"  {task['task']:<24} {task['state']}" + (f"  declared {task['activity']}" if task["activity"] else ""))
    if jobs is not None:
        lines.append(f"Jobs {len(jobs['live'])} live   {jobs['stale_count']} stale   "
                     f"{jobs['done']} done ({jobs['failed']} nonzero)   {jobs['unreadable']} unreadable")
        for job in jobs["live"]:
            lines.append(f"  {job['job']}  {job['state']}  updated {show(job['updated'])}")
        for job in jobs["recent_stale"]:
            lines.append(f"  stale  {job}")
    lines.extend(f"Warning: {warning}" for warning in data["warnings"])
    return "\n".join(lines)
