import json
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from upe import __main__ as cli
from upe import admission, flow as flow_module
from upe.admission import (AdmissionError, Entry, Gate, Proc, Snapshot, State, WAITER_STALE_S, in_use, is_editor,
                           project_of)
from upe.editor import Editor
from upe.unity_cli import UnityCli

EDITOR = "C:/work/Unity/6000.3.0f1/Editor/Unity.exe"
CLI = "C:/work/Unity/bin/unity.exe"
TOOLS = "C:/work/Unity/6000.3.0f1/Editor/Data/Tools"


def editor_proc(pid, project="C:/work/slots/s1", parent=1, command=None):
    return Proc(pid, parent, "Unity.exe", EDITOR.replace("/", "\\"),
                command if command is not None else f'"{EDITOR}" -batchmode -projectPath "{project}"')


def snap(*editors, table=()):
    return lambda: Snapshot(tuple(table), tuple(editors))


def dead_pid() -> int:
    done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    return int(done.stdout)


class ProcessFilterTests(unittest.TestCase):
    def test_only_the_editor_executable_counts(self):
        self.assertTrue(is_editor(editor_proc(1)))
        self.assertTrue(is_editor(Proc(2, 1, "unity.exe", "C:\\WORK\\2022.3.1f1\\EDITOR\\UNITY.EXE", "")))  # case-blind

    def test_the_cli_shares_the_name_but_not_the_path(self):
        cli_proc = Proc(3, 1, "unity.exe", CLI.replace("/", "\\"), f'{CLI} test "C:/work/slots/s1"')
        self.assertFalse(is_editor(cli_proc))
        self.assertFalse(is_editor(cli_proc, editor_exe=EDITOR, cli_exe=CLI))

    def test_helpers_and_the_hub_do_not_count(self):
        for name, path in (("Unity Hub.exe", "C:/Program Files/Unity Hub/Unity Hub.exe"),
                           ("UnityShaderCompiler.exe", f"{TOOLS}/UnityShaderCompiler.exe"),
                           ("UnityPackageManager.exe", "C:/work/Unity/Editor/Data/Resources/PackageManager/Server/UnityPackageManager.exe"),
                           ("Unity.Licensing.Client.exe", "C:/work/Unity/Editor/Data/Resources/Licensing/Client/Unity.Licensing.Client.exe"),
                           ("UnityCrashHandler64.exe", f"{TOOLS}/UnityCrashHandler64.exe"),
                           ("Unity.ILPP.Runner.exe", f"{TOOLS}/BuildPipeline/Compilation/Unity.ILPP.Runner/Unity.ILPP.Runner.exe"),
                           ("UnityAutoQuitter.exe", f"{TOOLS}/UnityAutoQuitter.exe"),
                           ("UnityYAMLMerge.exe", f"{TOOLS}/UnityYAMLMerge.exe")):
            with self.subTest(name=name):
                self.assertFalse(is_editor(Proc(4, 1, name, path, f'"{path}"')))

    def test_an_asset_import_worker_is_part_of_its_editor(self):
        worker = editor_proc(5, command=f'"{EDITOR}" "-adb2" "-batchMode" "-noUpm" "-name" "AssetImportWorker0" '
                                        f'"-projectPath" "C:/work/game"')
        self.assertFalse(is_editor(worker))

    def test_an_unreadable_unity_exe_counts(self):
        self.assertTrue(is_editor(Proc(6, 1, "Unity.exe", None, None)))

    def test_the_named_editor_counts_wherever_it_is(self):
        odd = Proc(7, 1, "Unity.exe", "C:\\work\\u\\Unity.exe", "")
        self.assertFalse(is_editor(odd))
        self.assertTrue(is_editor(odd, editor_exe="C:/work/u/Unity.exe"))

    def test_project_of_reads_either_spelling(self):
        self.assertEqual(project_of('x -projectpath "C:/work/Game"'), project_of("x -projectPath C:\\work\\game"))
        self.assertEqual(project_of('x "-projectPath" "C:/work/game"'), project_of("x -projectPath C:\\work\\game"))
        self.assertIsNone(project_of("x -batchmode"))


class InUseTests(unittest.TestCase):
    def entry(self, pid=100, project="C:/work/slots/s1"):
        return Entry("id", pid, None, project, "batch Editor", 0.0, expires=1e12)

    def test_an_external_gui_editor_counts(self):
        gui = editor_proc(10, project="C:/work/game")
        self.assertEqual(in_use([], snap(gui)()), 1)

    def test_a_reservation_and_its_editor_are_one(self):
        self.assertEqual(in_use([self.entry()], snap(editor_proc(11))()), 1)

    def test_a_reservation_whose_editor_has_not_appeared_counts(self):
        self.assertEqual(in_use([self.entry()], snap()()), 1)

    def test_an_editor_started_by_the_reserving_process_is_paired_through_the_cli(self):
        # upe (100) -> unity CLI (200) -> Editor (300), whose command line names another spelling of the path.
        editor = editor_proc(300, project="elsewhere", parent=200)
        table = [(100, 1, "python.exe"), (200, 100, "unity.exe"), (300, 200, "Unity.exe")]
        self.assertEqual(in_use([self.entry(100)], snap(editor, table=table)()), 1)
        self.assertEqual(in_use([self.entry(999)], snap(editor, table=table)()), 2)

    def test_a_child_older_than_its_named_parent_is_not_its_child(self):
        editor = editor_proc(300, project="elsewhere", parent=100)
        table = [(100, 1, "python.exe"), (300, 100, "Unity.exe")]
        born = {100: 50, 300: 10}  # the Editor is older: 100 is a reused id
        self.assertEqual(in_use([self.entry(100)], snap(editor, table=table)(), born.get), 2)


class GateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def gate(self, scan=None, limit=3, **kw):
        kw.setdefault("poll_s", 0.02)
        return Gate(self.dir, limit, scan=scan or snap(), **kw)

    def state(self) -> State:
        return State.load(self.dir / "editors.json")

    def test_a_gui_editor_leaves_room_for_two(self):
        gate = self.gate(snap(editor_proc(10, project="C:/work/game")), queue_limit_s=0.2)
        gate.admit("C:/work/slots/s1", "batch Editor", 60)
        gate.admit("C:/work/slots/s2", "batch Editor", 60)
        with self.assertRaises(AdmissionError) as ctx:
            gate.admit("C:/work/slots/s3", "batch Editor", 60)
        self.assertIn("3 of 3", str(ctx.exception))
        self.assertEqual((len(self.state().reservations), self.state().waiting), (2, []))  # the waiter is gone

    def test_the_queue_wakes_when_an_editor_ends(self):
        told = []
        gate = self.gate(on_wait=told.append)
        tickets = [gate.admit(f"C:/work/slots/s{i}", "batch Editor", 60) for i in range(3)]
        got = []
        waiter = threading.Thread(target=lambda: got.append(gate.admit("C:/work/slots/s9", "unity test", 60)))
        waiter.start()
        time.sleep(0.3)
        self.assertEqual(got, [])
        self.assertEqual(len(self.state().waiting), 1)
        self.assertEqual(gate.report()["waiting"][0]["what"], "unity test")
        gate.release(tickets[0])
        waiter.join(5)
        self.assertEqual(len(got), 1)
        self.assertEqual(told[0]["in_use"], 3)
        self.assertIn("queued for a Unity Editor", told[0]["message"])
        self.assertIsNone(told[-1])  # admitted after waiting
        self.assertEqual(len(self.state().reservations), 3)

    def test_a_dead_holders_reservation_is_dropped(self):
        State([Entry(f"x{i}", dead_pid(), None, f"C:/work/slots/s{i}", "batch Editor", 0.0, expires=time.time() + 3600)
               for i in range(3)]).save(self.dir / "editors.json")
        gate = self.gate(queue_limit_s=0.2)
        gate.admit("C:/work/slots/s9", "batch Editor", 60)
        self.assertEqual([e.project for e in self.state().reservations], ["C:/work/slots/s9"])

    def test_an_expired_reservation_is_dropped(self):
        import os
        State([Entry(f"x{i}", os.getpid(), None, f"C:/work/slots/s{i}", "batch Editor", 0.0, expires=time.time() - 1)
               for i in range(3)]).save(self.dir / "editors.json")
        self.gate(queue_limit_s=0.2).admit("C:/work/slots/s9", "batch Editor", 60)
        self.assertEqual(len(self.state().reservations), 1)

    def test_a_waiter_ahead_goes_first(self):
        import os
        now = time.time()
        State(waiting=[Entry("ahead", os.getpid(), None, "C:/work/slots/s1", "unity test", now, order=1, seen=now)],
              next=2).save(self.dir / "editors.json")
        gate = self.gate(snap(editor_proc(10, "C:/work/game"), editor_proc(11, "C:/work/other")), queue_limit_s=0.2)
        with self.assertRaises(AdmissionError):  # one free, and it is the earlier waiter's
            gate.admit("C:/work/slots/s2", "batch Editor", 60)

    def test_a_stale_waiter_is_dropped(self):
        import os
        old = time.time() - WAITER_STALE_S - 1
        State(waiting=[Entry("gone", os.getpid(), None, "C:/work/slots/s1", "unity test", old, order=1, seen=old)],
              next=2).save(self.dir / "editors.json")
        self.gate(snap(editor_proc(10, "C:/work/game"), editor_proc(11, "C:/work/other")), queue_limit_s=0.2).admit(
            "C:/work/slots/s2", "batch Editor", 60)

    def test_an_editor_already_on_the_project_needs_no_more_room(self):
        editors = [editor_proc(10, "C:/work/a"), editor_proc(11, "C:/work/b"), editor_proc(12, "C:/work/slots/s1")]
        self.gate(snap(*editors), queue_limit_s=0.2).admit("C:/work/slots/s1", "unity open", 60)

    def test_zero_turns_the_cap_off(self):
        with self.gate(snap(*(editor_proc(i, f"C:/work/{i}") for i in range(5))), limit=0).hold("C:/work/x", "batch", 1):
            pass
        self.assertFalse((self.dir / "editors.json").exists())

    def test_a_wait_that_is_refused_still_ends_for_the_one_told_of_it(self):
        told = []
        gate = self.gate(on_wait=told.append, queue_limit_s=0.2)
        for i in range(3):
            gate.admit(f"C:/work/slots/s{i}", "batch Editor", 60)
        told.clear()
        with self.assertRaises(AdmissionError) as ctx:
            gate.admit("C:/work/slots/s9", "unity test", 60)
        self.assertIn("`upe editor close`", str(ctx.exception))
        self.assertIn("`upe editor close`", told[0]["message"])
        self.assertIsNone(told[-1])  # a job's record does not keep saying `queued`
        self.assertEqual([i for i, t in enumerate(told) if t is None], [len(told) - 1])

    def test_a_launch_that_never_waited_tells_no_one(self):
        told = []
        self.gate(on_wait=told.append).admit("C:/work/slots/s1", "batch Editor", 60)
        self.assertEqual(told, [])

    def test_a_table_that_cannot_be_read_refuses_the_launch_and_status_says_so(self):
        def unread():
            raise AdmissionError("the process table could not be read")

        gate = self.gate(unread)
        with self.assertRaises(AdmissionError):
            gate.admit("C:/work/slots/s1", "batch Editor", 60)
        self.assertEqual((self.state().reservations, self.state().waiting), ([], []))
        report = gate.report()
        self.assertEqual((report["in_use"], report["running"], report["limit"]), (None, None, 3))
        self.assertIn("could not be read", report["error"])
        self.assertIn("not counted", cli._render_editors(report))

    @unittest.skipUnless(sys.platform == "win32", "the process table is read on Windows only")
    def test_an_empty_process_table_is_one_that_was_not_read(self):
        with mock.patch("upe.editor._process_table", return_value=[]):
            with self.assertRaises(AdmissionError) as ctx:
                admission.snapshot()
            self.assertIn("cannot be counted", str(ctx.exception))
            with self.assertRaises(AdmissionError):  # the gate's own scan: no Editor starts uncounted
                Gate(self.dir, 3).admit("C:/work/slots/s1", "batch Editor", 60)
        self.assertEqual(self.state().reservations, [])

    def test_hold_gives_the_room_back_even_on_an_error(self):
        gate = self.gate()
        with self.assertRaises(RuntimeError):
            with gate.hold("C:/work/slots/s1", "batch Editor", 60):
                self.assertEqual(len(self.state().reservations), 1)
                raise RuntimeError
        self.assertEqual(self.state().reservations, [])


BURST_CHILD = textwrap.dedent("""
    import json, sys, time
    from pathlib import Path
    from upe.admission import Gate, Snapshot
    state, out, i = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]

    def slow_scan():
        time.sleep(0.05)  # a process table read takes time: the window the lock must close
        return Snapshot((), ())

    gate = Gate(state, 3, scan=slow_scan, poll_s=0.05)
    while not (state / "go").exists():
        time.sleep(0.005)
    with gate.hold(f"C:/work/slots/s{i}", "batch Editor", 60):
        began = time.time()
        time.sleep(0.4)
        ended = time.time()
    out.write_text(json.dumps([began, ended]))
""")


class BurstTests(unittest.TestCase):
    def test_a_burst_of_launches_never_runs_more_than_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            script = tmp / "child.py"
            script.write_text(BURST_CHILD, encoding="utf-8")
            n = 8
            children = [subprocess.Popen([sys.executable, str(script), str(tmp / "state"), str(tmp / f"out{i}.json"), str(i)])
                        for i in range(n)]
            time.sleep(1.0)  # every child imported and waiting for the start
            (tmp / "state").mkdir(exist_ok=True)
            (tmp / "state" / "go").write_text("")
            for child in children:
                self.assertEqual(child.wait(60), 0)
            spans = [json.loads((tmp / f"out{i}.json").read_text()) for i in range(n)]
            events = sorted([(b, 1) for b, _ in spans] + [(e, -1) for _, e in spans], key=lambda x: (x[0], x[1]))
            running = peak = 0
            for _, step in events:
                running += step
                peak = max(peak, running)
            self.assertEqual(peak, 3)
            self.assertEqual(State.load(tmp / "state" / "editors.json").reservations, [])


class LaunchPathTests(unittest.TestCase):
    """Every Editor launch goes through the gate; calls that start none do not wait for it."""

    class FakeGate:
        def __init__(self):
            self.held = []
            self.inside = False

        def hold(self, project, what, expected_s):
            gate = self

            class Hold:
                def __enter__(self):
                    gate.held.append((str(project), what))
                    gate.inside = True

                def __exit__(self, *exc):
                    gate.inside = False

            return Hold()

    def test_a_batch_editor_runs_inside_the_hold(self):
        gate, seen = self.FakeGate(), []

        def runner(argv, **kw):
            seen.append(gate.inside)
            return subprocess.CompletedProcess(argv, 0)

        with tempfile.TemporaryDirectory() as tmp:
            Editor("U.exe", runner=runner, gate=gate).refresh(tmp, Path(tmp) / "l.log")
        self.assertEqual((seen, gate.held[0][1]), ([True], "batch Editor"))

    def test_cli_test_and_open_wait_for_room_and_the_rest_do_not(self):
        gate, seen = self.FakeGate(), []

        def runner(argv, **kw):
            seen.append((argv[1], gate.inside))
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        unity = UnityCli("unity.exe", runner=runner, gate=gate)
        unity.test("C:/work/slots/s1")
        unity.open("C:/work/slots/s1")
        unity.status("C:/work/slots/s1")
        unity.close("C:/work/slots/s1")
        unity.command("C:/work/slots/s1", "x")
        unity.pipeline_install("C:/work/slots/s1")
        self.assertEqual(seen, [("test", True), ("open", True), ("status", False), ("close", False),
                                ("command", False), ("pipeline", False)])

    def test_the_flow_gives_its_editor_and_cli_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            config = cli.Config(repo=tmp / "game", root=tmp / "work", golden=tmp / "golden", unity_editor=Path(EDITOR),
                                unity_cli=Path(CLI))
            flow = cli.Flow(config)
            self.assertIs(flow.editor.gate, flow.editor_gate)
            with mock.patch.object(flow_module.UnityCli, "check_version"):
                self.assertIs(flow.cli.gate, flow.editor_gate)
            self.assertEqual(flow.editor_gate.limit, 3)
            self.assertEqual(flow.editor_gate.path, tmp / "work" / ".upe" / "editors.json")
            said, queued = [], []
            flow._say, flow._queued = said.append, queued.append
            flow._editor_queue({"message": "queued for a Unity Editor"})
            flow._editor_queue(None)
            self.assertEqual((said, queued), (["queued for a Unity Editor"], [{"message": "queued for a Unity Editor"}, None]))

    def test_a_lands_limit_grows_by_the_time_its_job_waited_for_room(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            flow = cli.Flow(cli.Config(repo=tmp / "game", root=tmp / "work", golden=tmp / "golden",
                                       unity_editor=Path(EDITOR), unity_cli=Path(CLI)))
            flow._say = lambda text: None
            flow._editor_queue({"message": "queued", "waited_s": 30})
            flow._editor_queue({"message": "queued", "waited_s": 40})
            self.assertEqual(flow.queued_s, 40)  # one wait, told twice
            flow._editor_queue(None)
            flow._editor_queue({"message": "queued", "waited_s": 5})
            self.assertEqual(flow.queued_s, 45)  # a second wait adds to the first
            facts = flow._job_facts("land-x-20260101T000000", {"state": "running", "queued_s": 45})
            self.assertEqual(facts["queued_s"], 45)
            self.assertEqual(flow._job_facts("land-x-20260101T000000", {"state": "running", "queued_s": "45"})["queued_s"], 0)
            land = flow._bounded(flow_module.Land(running=True, queued_s=45), None)
            self.assertEqual(land.limit_s, flow.land_limit_s() + 45)


class ConfigTests(unittest.TestCase):
    def test_default_explicit_and_refused_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            path = tmp / "tool" / "upe.toml"
            path.parent.mkdir()
            base = f'repo = "{(tmp / "g").as_posix()}"\nroot = "{(tmp / "w").as_posix()}"\ngolden = "{(tmp / "o").as_posix()}"\n'
            path.write_text(base, encoding="utf-8")
            self.assertEqual(cli.Config.load(path).max_concurrent_editors, 3)
            for text, want in (("max_concurrent_editors = 2\n", 2), ("max_concurrent_editors = 0\n", 0)):
                path.write_text(base + text, encoding="utf-8")
                self.assertEqual(cli.Config.load(path).max_concurrent_editors, want)
            for bad in ("max_concurrent_editors = -1\n", "max_concurrent_editors = true\n", 'max_concurrent_editors = "3"\n',
                        "max_concurrent_editors = 2.5\n"):
                with self.subTest(bad=bad):
                    path.write_text(base + bad, encoding="utf-8")
                    with self.assertRaises(cli.FlowError):
                        cli.Config.load(path)

    def test_slot_pools_are_read_and_a_wrong_table_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            path = tmp / "tool" / "upe.toml"
            path.parent.mkdir()
            base = f'repo = "{(tmp / "g").as_posix()}"\nroot = "{(tmp / "w").as_posix()}"\ngolden = "{(tmp / "o").as_posix()}"\n'
            path.write_text(base, encoding="utf-8")
            self.assertEqual(cli.Config.load(path).slot_pools, {})
            path.write_text(base + '[slot_pools]\nlong-runs = ["s1", "s4"]\n', encoding="utf-8")
            self.assertEqual(cli.Config.load(path).slot_pools, {"long-runs": ("s1", "s4")})
            for bad in ('slot_pools = "s1"\n', "[slot_pools]\nlong-runs = []\n", '[slot_pools]\nlong-runs = "s1"\n',
                        "[slot_pools]\nlong-runs = [1]\n"):
                with self.subTest(bad=bad):
                    path.write_text(base + bad, encoding="utf-8")
                    with self.assertRaises(cli.FlowError):
                        cli.Config.load(path)

    def test_the_example_config_caps_at_three(self):
        text = (Path(__file__).resolve().parents[1] / "upe.example.toml").read_text(encoding="utf-8")
        self.assertIn("\nmax_concurrent_editors = 3\n", text)


if __name__ == "__main__":
    unittest.main()
