import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from upe import __main__ as cli
from upe import admission, judge
from upe.claims import write_atomic
from upe.flow import process_created


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.config = self.home / "upe.toml"
        self.config.write_text('repo = "game"\nroot = "work"\ngolden = "golden"\nmax_slots = 8\n', encoding="utf-8")
        self.root = self.home / "work"
        self.state = self.root / ".upe"
        self.pid = os.getpid()
        self.created = process_created(self.pid)

    def write(self, name, data):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--config", str(self.config), *args])
        return code, out.getvalue(), err.getvalue()

    def observe(self, *args):
        code, out, err = self.run_cli(*args, "monitor")
        self.assertEqual((code, err), (0, ""))
        return json.loads(out) if "--json" in args else out

    def test_empty_snapshot_never_creates_state_or_changes_priorities(self):
        with patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())), \
                patch.object(cli, "lower_own_priority") as lower, patch.object(judge, "apply") as apply, \
                patch("upe.monitor.gpus", return_value=None):
            data = self.observe("--json")
            text = self.observe()
        self.assertEqual(set(data), {"version", "taken", "host", "editors", "slots", "tasks", "jobs", "queue", "warnings"})
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["slots"], {"limit": 8, "items": []})
        self.assertEqual(data["editors"]["in_use"], 0)
        self.assertEqual(data["queue"], [])
        self.assertIsNone(data["host"]["gpus"])
        self.assertIn("GPU unavailable", text)
        self.assertFalse(self.root.exists())
        lower.assert_not_called()
        apply.assert_not_called()

    def test_no_background_job_even_with_internal_flags(self):
        with patch.object(cli, "detach") as detach, patch.object(cli, "_job_update") as update:
            for args in (["--detach"], ["--job-id", "existing"]):
                code, out, err = self.run_cli("--json", *args, "monitor")
                self.assertEqual(code, 2)
                self.assertIn("error", json.loads(out + err))
        detach.assert_not_called()
        update.assert_not_called()

    def test_job_can_publish_while_a_snapshot_finishes_reading_the_old_record(self):
        path = self.state / "jobs" / "land-a-20260101T000000.json"
        self.write("jobs/" + path.name, {"state": "running"})
        with path.open(encoding="utf-8") as reader, patch("upe.claims.time.sleep", side_effect=lambda _: reader.close()):
            write_atomic(path, '{"state": "done"}')
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"state": "done"})

    def test_slots_declarations_and_editor_queue_share_one_read_only_view(self):
        with self.config.open("a") as out:
            out.write('max_concurrent_editors = 2\n[slot_pools]\nslow = ["s2"]\n')
        self.write("slots.json", {"s10": "base:dash", "s1": "dash", "s2": None, "s3": "merge:dash"})
        for task, state in (("dash", "working"), ("old", "finished")):
            self.write(f"tasks/{task}.json", dict(task_id=task, state=state, brief="private", claim=[], base="", target="main"))
        self.write("activity/dash.json", {"activity": "testing", "note": "private"})
        self.write("claims.json", {"dash": {"entries": ["private"]}})
        slot = str(self.root / "slots" / "s1")
        snap = admission.Snapshot((), (
            admission.Proc(1, 0, "Unity.exe", command_line=f'-projectPath "{slot}"'),
            admission.Proc(2, 0, "Unity.exe", command_line='-projectPath "C:/work/private"')))
        now = time.time()
        hold = admission.Entry("r", self.pid, self.created, slot, "private", now, expires=now + 90)
        wait = admission.Entry("w", self.pid, self.created, str(self.root / "slots" / "s3"), "unity test",
                               now - 60, order=2, seen=now)
        gone = admission.Entry("g", self.pid, self.created, "private", "private", now, order=1, seen=now - 300)
        admission.State([hold], [wait, gone]).save(self.state / "editors.json")
        job = "land-dash-20260101T000000"
        self.write(f"jobs/{job}.json", dict(state="running", pid=self.pid, created=self.created, argv=["private"],
                                           log="private", stage="private", queued={"message": "private"}))

        def files():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}

        before = files()
        with patch("upe.admission.snapshot", return_value=snap) as scan, patch("upe.monitor.gpus", return_value=None):
            data = self.observe("--json")
            scan.assert_called_once()
            text = self.observe()
        self.assertEqual(files(), before)
        self.assertNotIn("private", text + json.dumps(data))
        self.assertNotIn(str(self.home), text + str(data))
        self.assertEqual(data["editors"], dict(limit=2, running=2, reserved=1, in_use=2, available=0))
        slots = data["slots"]["items"]
        self.assertEqual([(s["slot"], s["owner"], s["pool"], s["editors"]) for s in slots],
                         [("s1", "dash", None, 1), ("s2", None, "slow", 0),
                          ("s3", "merge:dash", None, 0), ("s10", "base:dash", None, 0)])
        self.assertEqual([s["state"] for s in slots], ["busy", "parked", "busy", "busy"])
        self.assertEqual(data["tasks"], [{"task": "dash", "state": "working", "activity": "testing"}])
        self.assertEqual(len(data["queue"]), 1)
        first = data["queue"][0]
        self.assertEqual((first["job"], first["slot"], first["reason"], first["ahead"]), (job, "s3", "editor_limit", 0))
        self.assertGreaterEqual(first["waited_s"], 59)
        self.assertIn("parked", text)
        self.assertIn("Editor limit", text)

    def test_process_identity_beats_old_stage_or_queue_messages(self):
        live = "start-dash-20260101T000000"
        self.write(f"jobs/{live}.json", dict(state="started", pid=self.pid, created=self.created, updated="2001-01-01"))
        for n in range(7):
            self.write(f"jobs/land-a-20260101T00000{n}.json",
                       dict(state="running", pid=self.pid, created=1, queued={"message": "private"}))
        self.write("jobs/land-b-20260101T000000.json", dict(state="done", exit_code=3, error="private"))
        self.write("jobs/land-c-20260101T000000.json", dict(state="running"))
        self.write("jobs/land-d-20260101T000000.json", [])
        with patch("upe.monitor.gpus", return_value=None), patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())):
            data = self.observe("--json")
        jobs = data["jobs"]
        self.assertEqual([j["job"] for j in jobs["live"]], [live])
        self.assertEqual((jobs["done"], jobs["failed"], jobs["unreadable"]), (1, 1, 2))
        self.assertEqual(jobs["stale_count"], 7)
        self.assertEqual(len(jobs["recent_stale"]), 5)
        self.assertEqual(jobs["recent_stale"][0], "land-a-20260101T000006")
        self.assertEqual(data["queue"], [])
        self.assertNotIn("private", str(data))

    def test_invalid_queue_pid_does_not_reach_windows_or_expose_paths(self):
        now = time.time()
        entry = admission.Entry("w", 2**80, None, "private", "private", now, seen=now)
        admission.State(waiting=[entry]).save(self.state / "editors.json")
        with patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())), \
                patch("upe.monitor.gpus", return_value=None):
            data = self.observe("--json")
        self.assertIsNone(data["queue"])
        self.assertIsNone(data["editors"]["in_use"])
        self.assertIn("Editor admission record unavailable", data["warnings"])
        self.assertNotIn("private", str(data))

    def test_bad_records_and_unreadable_processes_are_unknown(self):
        self.write("slots.json", ["private"])
        self.write("tasks/broken.json", {})
        self.write("editors.json", {"waiting": ["private"]})
        with patch("upe.admission.snapshot", side_effect=admission.AdmissionError("private")), \
                patch("upe.monitor.gpus", return_value=None):
            data = self.observe("--json")
        self.assertIsNone(data["slots"]["items"])
        self.assertIsNone(data["queue"])
        for key in ("running", "in_use", "reserved", "available"):
            self.assertIsNone(data["editors"][key])
        self.assertTrue(data["warnings"])
        self.assertNotIn("private", str(data))

    def test_watch_emits_one_json_object_per_sample_and_stops_cleanly(self):
        with patch("upe.monitor.host", return_value={"cpu_percent": 0, "ram_used_mib": 0, "ram_total_mib": 1, "gpus": None}), \
                patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())), \
                patch.object(cli.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            code, out, err = self.run_cli("monitor", "--watch", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([json.loads(line)["version"] for line in out.splitlines()], [1, 1])

    def test_watch_reuses_only_unchanged_results_and_rechecks_running_jobs(self):
        complete = "land-a-20260101T000000"
        active = "land-b-20260101T000000"
        self.write(f"jobs/{complete}.json", dict(state="done", exit_code=0))
        self.write(f"jobs/{active}.json", dict(state="running", pid=self.pid, created=self.created))
        reads = []
        read = cli.Flow.job_read

        def count(flow, job):
            reads.append(job)
            return read(flow, job)

        ticks = iter(range(3))

        def tick(seconds):
            step = next(ticks)
            if step == 0:
                self.write(f"jobs/{active}.json", dict(state="done", exit_code=2))
            elif step == 1:
                self.write(f"jobs/{complete}.json", dict(state="done", exit_code=123))
            else:
                raise KeyboardInterrupt

        with patch("upe.monitor.host", return_value={"cpu_percent": 0, "ram_used_mib": 0, "ram_total_mib": 1, "gpus": None}), \
                patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())), \
                patch.object(cli.Flow, "job_read", count), patch.object(cli.time, "sleep", side_effect=tick):
            code, out, err = self.run_cli("--json", "monitor", "--watch")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([json.loads(line)["jobs"]["failed"] for line in out.splitlines()], [0, 1, 2])
        self.assertEqual(reads.count(active), 2)
        self.assertEqual(reads.count(complete), 2)

    def test_queue_reports_order_without_exposing_arbitrary_project_or_action_names(self):
        now = time.time()
        entries = [admission.Entry(str(n), self.pid, self.created, str(self.root / "slots" / "private"),
                                   "private", now, order=n, seen=now) for n in (2, 1)]
        admission.State(waiting=entries).save(self.state / "editors.json")
        editors = tuple(admission.Proc(n, 0, "Unity.exe") for n in range(2))
        with patch("upe.admission.snapshot", return_value=admission.Snapshot((), editors)), \
                patch("upe.monitor.gpus", return_value=None):
            data = self.observe("--json")
        self.assertNotIn("private", str(data))
        self.assertEqual([(q["reason"], q["ahead"]) for q in data["queue"]],
                         [("editor_admission", 0), ("earlier_launch", 1)])

    def test_stale_list_orders_same_second_suffixes_numerically(self):
        for n in (2, 10):
            self.write(f"jobs/land-a-20260101T000000-{n}.json", dict(state="running", pid=self.pid, created=1))
        with patch("upe.monitor.gpus", return_value=None), patch("upe.admission.snapshot", return_value=admission.Snapshot((), ())):
            jobs = self.observe("--json")["jobs"]
        self.assertTrue(jobs["recent_stale"][0].endswith("-10"))


class TelemetryTests(unittest.TestCase):
    def test_host_cpu_excludes_idle_and_unavailable_is_distinct_from_zero(self):
        from upe import monitor
        with patch.object(monitor, "_cpu_times", side_effect=[(20, 50, 30), (30, 65, 35), (1, 2, 3), (2, 3, 3), None, None]), \
                patch.object(monitor.time, "sleep"), patch.object(monitor, "gpus", return_value=None), \
                patch.object(judge, "machine", side_effect=[judge.Machine(4, 8 << 20, 3 << 20), judge.Machine(4, 0, 0),
                                                          judge.Machine(4, 0, 0)]):
            self.assertEqual(monitor.host(), {"cpu_percent": 50, "ram_used_mib": 5, "ram_total_mib": 8, "gpus": None})
            idle = monitor.host()
            self.assertEqual(idle["cpu_percent"], 0)
            self.assertIsNone(idle["ram_total_mib"])
            self.assertIsNone(monitor.host()["cpu_percent"])

    def test_optional_gpu_probe_is_bounded_and_preserves_partial_metrics(self):
        from upe import monitor
        result = subprocess.CompletedProcess([], 0, "0, 0, 2048\n[N/A], 42, 4096\n")
        with patch.object(subprocess, "run", side_effect=[result, FileNotFoundError, subprocess.TimeoutExpired("gpu", 2),
                                                        subprocess.CompletedProcess([], 1, "private")]) as run:
            self.assertEqual(monitor.gpus(), [{"utilization_percent": 0, "vram_used_mib": 0, "vram_total_mib": 2048},
                                              {"utilization_percent": None, "vram_used_mib": 42, "vram_total_mib": 4096}])
            self.assertTrue(Path(run.call_args.args[0][0]).is_absolute())
            self.assertLessEqual(run.call_args.kwargs["timeout"], 3)
            for _ in range(3):
                self.assertIsNone(monitor.gpus())
