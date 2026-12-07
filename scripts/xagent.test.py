#!/usr/bin/env python3
"""Black-box xagent regressions. Vendor CLIs are replaced, Git and processes are real; one wait race runs in-process."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
XAGENT = Path(os.environ.get("XAGENT_UNDER_TEST", ROOT / "bin/xagent"))
STUB = r'''#!/usr/bin/env python3
import json, os, pathlib, signal, socket, subprocess, sys, time
agent = pathlib.Path(sys.argv[0]).name
case = os.environ.get('XAGENT_TEST_CASE', 'pass')
if os.environ.get('XAGENT_TEST_ARGV'):
    pathlib.Path(os.environ['XAGENT_TEST_ARGV']).write_text(json.dumps(sys.argv[1:]))
if agent == 'grok': os.chdir(sys.argv[sys.argv.index('--cwd')+1])
if agent == 'codex': os.chdir(sys.argv[sys.argv.index('-C')+1])
if os.environ.get('XAGENT_TEST_LAUNCHES'):
    with open(os.environ['XAGENT_TEST_LAUNCHES'], 'a') as launches: launches.write('launch\n')
    # The first XAGENT_TEST_LOSE launches lose agy's startup race.
    if len(open(os.environ['XAGENT_TEST_LAUNCHES']).read().split()) <= int(os.environ.get('XAGENT_TEST_LOSE', '0')):
        print('error: failed to start conversation: backend returned an empty conversation id', file=sys.stderr)
        sys.exit(1)
reply = 'Completed.\nSTATUS: PASS\n'
used = json.loads(os.environ.get('XAGENT_TEST_USAGE') or 'null')
report = {'modelUsage': {name: {} for name in used}} if used else {}
invalid_json = {'json_null': None, 'json_array': [], 'json_number': 42, 'json_null_changed': None}
def git(*args): subprocess.run(['git', *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if case == 'nonfinal': reply = 'STATUS: PASS\nThe review is not completed.\n'
if case == 'quoted': reply = 'An example:\n> STATUS: PASS\n'
if case == 'fenced': reply = 'Example:\n```text\nSTATUS: PASS\n```\n'
if case == 'unclosed_fence': reply = 'Example:\n```text\nSTATUS: PASS\n'
if case == 'indented': reply = 'Example:\n\n    STATUS: PASS\n'
if case == 'tab': reply = 'Example:\n\n\tSTATUS: PASS\n'
if case == 'untracked': pathlib.Path('draft.txt').write_text('reader changed draft\n')
if case == 'json_null_changed': pathlib.Path('reader-change.txt').write_text('reader changed checkout\n')
if case == 'python_read': subprocess.run([sys.executable, '-c', 'import fixture_module'], check=True)
if case in ('staged', 'commit'):
    pathlib.Path('tracked.txt').write_text('reader changed tracked\n')
    git('add', 'tracked.txt')
    if case == 'commit': git('-c','user.name=fixture','-c','user.email=fixture@local','-c','commit.gpgsign=false','commit','-qm','reader changed')
if case == 'wait':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(os.environ['XAGENT_TEST_SOCKET'])
        s.sendall(json.dumps({'pid':os.getpid()}).encode())
    time.sleep(30)
if case == 'slow': time.sleep(1)
if case == 'crash': sys.exit(1)
if os.environ.get('XAGENT_TEST_WORKER_REPORT'):
    out = pathlib.Path(os.environ['XAGENT_TEST_OUT'])
    if os.environ['XAGENT_TEST_WORKER_REPORT'] == 'symlink':
        (out / 'elsewhere.txt').write_text('not xagent\'s\n')
        (out / 'result.md').unlink()
        (out / 'result.md').symlink_to(out / 'elsewhere.txt')
    elif os.environ['XAGENT_TEST_WORKER_REPORT'] == 'delete': (out / 'result.md').unlink()
    else: (out / 'result.md').write_text('# Worker report\n' + 'detail\n' * 114)
    if os.environ['XAGENT_TEST_WORKER_REPORT'] == 'clobber': (out / 'worker-result.md').write_text('earlier\n')
if case == 'partial_timeout':
    sys.stdout.buffer.write(b'Partial findings.\n\xe2\x80'); sys.stdout.flush()
    time.sleep(30)
if os.environ.get('XAGENT_TEST_STDERR'):
    print(os.environ['XAGENT_TEST_STDERR'], file=sys.stderr)
    sys.exit(1)
if agent == 'claude': print(json.dumps(invalid_json[case]) if case in invalid_json else json.dumps({'result':reply, **report}))
elif agent == 'grok': print(json.dumps(invalid_json[case]) if case in invalid_json else json.dumps({'text':reply, **report}))
elif agent == 'codex':
    if used: print('model: ' + used[0])
    pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_text(reply)
else: print(reply)
'''
# Each CLI's own model and effort flags, from its --help at the versions xagent-e2e.sh exercises.
SELECTION_MODELS = {"claude": "claude-opus-5-5[1m]", "codex": "gpt-6-astra", "grok": "grok-test-2", "gemini": "gemini-test-3", "pi": "openai/gpt-test-1"}
SELECTION_FLAGS = {
    "claude": lambda model, effort: [("--model", model), ("--effort", effort)],
    "codex": lambda model, effort: [("-m", model), ("-c", f'model_reasoning_effort="{effort}"')],
    "grok": lambda model, effort: [("-m", model), ("--reasoning-effort", effort)],
    "gemini": lambda model, effort: [("--model", model), ("--effort", effort)],
    "pi": lambda model, effort: [("--model", model), ("--thinking", effort)],
}
# Runs the command after it as xagent with time.monotonic() stopped, as macOS stops it while the computer sleeps.
# subprocess is imported first, so its own waits keep the real clock.
ASLEEP = "import runpy, subprocess, sys, time; time.monotonic = lambda: 0.0; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
# Runs the command after the delay as xagent with its relaunch delay fixed at that many seconds, so the tests need not wait 1-3 s.
FAST_RELAUNCH = "import importlib.machinery, importlib.util, sys; loader = importlib.machinery.SourceFileLoader('xagent_run', sys.argv[2]); xagent = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader)); loader.exec_module(xagent); xagent.AGY_RELAUNCH_DELAY = (float(sys.argv[1]),) * 2; sys.argv = sys.argv[2:]; sys.exit(xagent.main())"
LOST_RACE = "error: failed to start conversation: backend returned an empty conversation id"


class XAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xagent-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.binaries = self.base / "bin"
        self.binaries.mkdir()
        for name in ("claude", "codex", "grok", "agy", "pi"):
            executable = self.binaries / name
            executable.write_text(STUB)
            executable.chmod(0o755)
        self.brief = self.base / "brief.md"
        self.brief.write_text("Review this fixture without changing it.\n")
        (self.work / "tracked.txt").write_text("original\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=fixture", "-c", "user.email=fixture@local", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.env = {**os.environ, "PATH": str(self.binaries) + os.pathsep + os.environ["PATH"]}
        self.env.pop("XAGENT_DEPTH", None)
        self.env.pop("XAGENT_EPHEMERAL", None)
        # No start minimum unless a test sets one, so neither the host's free space nor its environment decides a run.
        self.env["XAGENT_MIN_FREE_MB"] = "0"

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.work), *args], check=True, capture_output=True)

    def args(self, out, agent="grok", work=None, timeout="10", mode="ro", extra=()):
        return [str(XAGENT), agent, mode, str(work or self.work), str(self.brief), str(out), timeout, *extra]

    def run_case(self, case, agent="grok", work=None, out=None, mode="ro", extra=(), timeout="10"):
        out = out or self.base / (case + "-" + agent.replace("/", "_"))
        result = subprocess.run(self.args(out, agent, work, timeout=timeout, mode=mode, extra=extra), env={**self.env, "XAGENT_TEST_CASE": case, "XAGENT_TEST_OUT": str(out)}, capture_output=True, text=True, timeout=15)
        self.assertTrue((out / "meta.json").exists(), result.stderr)
        return result, json.loads((out / "meta.json").read_text())

    def test_given_each_adapter_when_it_finishes_then_a_final_verdict_is_collected(self):
        for agent in ("claude", "codex", "grok", "gemini", "pi"):
            with self.subTest(agent=agent):
                result, meta = self.run_case("pass", agent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((meta["status"], meta["launch_retries"]), ("PASS", 0))
                self.assertIs(meta["changed_workdir"], False)
                self.assertRegex(meta["snapshot_before"], r"^[a-f0-9]{64}$")
                self.assertEqual(meta["snapshot_before"], meta["snapshot_after"])
                # A worker that leaves result.md alone has nothing kept, and result.md is the final reply.
                out = self.base / ("pass-" + agent)
                self.assertIsNone(meta["worker_result"])
                self.assertEqual((out / "result.md").read_text().strip(), "Completed.\nSTATUS: PASS")
                self.assertEqual((out / "reply.md").exists(), agent in ("codex", "gemini", "pi"))
                self.assertFalse(any(path.name.startswith("worker-result") for path in out.iterdir()))
                self.assertNotIn("result.md", (out / "prompt.md").read_text())

    def test_given_a_rw_worker_that_writes_result_md_then_its_report_is_kept_and_result_md_is_the_final_reply(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "1"
        report = "# Worker report\n" + "detail\n" * 114
        for agent in ("claude", "codex", "grok", "gemini", "pi"):
            with self.subTest(agent=agent):
                out = self.base / f"report-{agent}"
                result, meta = self.run_case("pass", agent, out=out, mode="rw")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((meta["status"], meta["reason"], meta["worker_result"]), ("PASS", None, "worker-result.md"))
                self.assertEqual((out / "result.md").read_text().strip(), "Completed.\nSTATUS: PASS")
                self.assertEqual((out / "worker-result.md").read_text(), report)
                self.assertIn(f"{out}/result.md", (out / "prompt.md").read_text())

    def test_given_a_worker_that_already_wrote_worker_result_md_then_its_report_gets_the_next_free_name(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "clobber"
        out = self.base / "clobber"
        _, meta = self.run_case("pass", "codex", out=out)
        self.assertEqual(meta["worker_result"], "worker-result-2.md")
        self.assertEqual((out / "worker-result.md").read_text(), "earlier\n")
        self.assertTrue((out / "worker-result-2.md").read_text().startswith("# Worker report\n"))
        self.assertEqual(meta["status"], "PASS")

    def test_given_a_worker_that_replaces_result_md_with_a_symlink_then_the_link_is_moved_not_followed(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "symlink"
        out = self.base / "symlink"
        _, meta = self.run_case("pass", "codex", out=out)
        self.assertEqual(meta["worker_result"], "worker-result.md")
        self.assertTrue((out / "worker-result.md").is_symlink())
        self.assertEqual((out / "elsewhere.txt").read_text(), "not xagent's\n")
        self.assertEqual((out / "result.md").read_text(), "Completed.\nSTATUS: PASS\n")

    def test_given_a_worker_report_and_a_timeout_then_the_report_and_the_partial_output_are_both_kept(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "1"
        for agent in ("gemini", "pi"):
            with self.subTest(agent=agent):
                out = self.base / f"timeout-{agent}"
                _, meta = self.run_case("partial_timeout", agent, out=out, timeout="1")
                self.assertEqual((meta["status"], meta["reason"], meta["worker_result"]), ("DROPOUT", "timeout", "worker-result.md"))
                # The stand-in is cut off mid-character, as a timeout can leave it.
                self.assertTrue((out / "result.md").read_text().startswith("Partial findings.\n"))
                self.assertTrue((out / "worker-result.md").read_text().startswith("# Worker report\n"))

    def test_given_a_worker_report_and_a_malformed_reply_then_the_report_is_kept_and_result_md_is_not_the_report(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "1"
        out = self.base / "malformed"
        _, meta = self.run_case("json_array", "claude", out=out)
        self.assertEqual((meta["status"], meta["reason"], meta["worker_result"]), ("DROPOUT", "execution_error", "worker-result.md"))
        self.assertEqual((out / "result.md").read_text(), "")
        self.assertTrue((out / "worker-result.md").read_text().startswith("# Worker report\n"))

    def test_given_a_worker_that_deleted_result_md_and_a_malformed_reply_then_result_md_is_still_there_and_empty(self):
        self.env["XAGENT_TEST_WORKER_REPORT"] = "delete"
        out = self.base / "deleted"
        _, meta = self.run_case("json_array", "claude", out=out)
        self.assertEqual((meta["status"], meta["reason"], meta["worker_result"]), ("DROPOUT", "execution_error", None))
        self.assertEqual((out / "result.md").read_text(), "")

    def test_given_codex_exits_without_a_reply_then_the_failure_reason_is_kept_and_result_md_is_empty(self):
        self.env["XAGENT_TEST_STDERR"] = "boom"
        out = self.base / "codex-no-reply"
        _, meta = self.run_case("pass", "codex", out=out)
        self.assertEqual((meta["status"], meta["reason"]), ("DROPOUT", "process_failed"))
        self.assertEqual((out / "result.md").read_text(), "")

    def test_given_gemini_run_then_agy_uses_its_own_configured_model(self):
        captured = self.base / "agy-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        for mode in ("ro", "rw"):
            with self.subTest(mode=mode):
                result, meta = self.run_case("pass", "gemini", out=self.base / f"gemini-{mode}", mode=mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(meta["status"], "PASS")
                args = json.loads(captured.read_text())
                self.assertEqual(args[args.index("--mode") + 1], "plan" if mode == "ro" else "accept-edits")
                self.assertNotIn("--model", args)

    def test_given_agy_declares_its_failure_not_retryable_then_the_dropout_reason_says_so(self):
        location = "Error: FAILED_PRECONDITION (code 400): User location is not supported for the API use."
        cases = (
            (location + '\nAGY_ERROR: {"short_error":"User location is not supported","retryable":false}', "not_retryable"),
            ('AGY_ERROR: {"short_error":"Overloaded","status":"UNAVAILABLE","error_code":503,"retryable":true}', "process_failed"),
            ('AGY_ERROR: {"short_error":"Unknown","error_code":500}', "process_failed"),
            ('AGY_ERROR: {"short_error":"cut off","retryable":false,}', "process_failed"),
            (location, "process_failed"),
        )
        for number, (line, reason) in enumerate(cases):
            with self.subTest(line=line):
                self.env["XAGENT_TEST_STDERR"] = line
                result, meta = self.run_case("pass", "gemini", out=self.base / f"agy-{number}")  # XAGENT_TEST_STDERR makes the stub fail
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual((meta["status"], meta["reason"], meta["exit"]), ("DROPOUT", reason, 1))
                self.assertIn(line, (self.base / f"agy-{number}" / "agent.log").read_text())

    def test_given_too_little_free_disk_space_then_xagent_refuses_before_starting_the_worker_and_says_why(self):
        captured = self.base / "low-space-argv.json"
        self.env.update(XAGENT_MIN_FREE_MB="1e12", XAGENT_TEST_ARGV=str(captured))
        out = self.base / "low-space"
        result, meta = self.run_case("pass", "codex", out=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((meta["status"], meta["reason"], meta["completed"], meta["exit"]), ("BLOCKED", "disk_full", True, None))
        self.assertIn("xagent: refused to start codex", result.stderr)
        self.assertIn("MiB free, below the start minimum (XAGENT_MIN_FREE_MB) of 1e+12 MiB", result.stderr)
        self.assertIn("refused to start codex", (out / "agent.log").read_text())
        self.assertFalse(captured.exists(), "the worker must not start")
        waited = self.xagent_wait(out)
        self.assertEqual(waited.stdout, f"{out.resolve()} status=BLOCKED completed=true reason=disk_full\n")

    def test_given_a_malformed_minimum_free_space_then_usage_fails(self):
        for value in ("-1", "nan", "lots"):
            with self.subTest(value=value):
                out = self.base / f"bad-min-{value}"
                result = subprocess.run(self.args(out), env={**self.env, "XAGENT_MIN_FREE_MB": value}, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse((out / "meta.json").exists())

    def test_given_a_cli_crashes_on_a_full_disk_then_the_dropout_reason_is_disk_full(self):
        # Each runtime's own wording: Rust (codex), Node (claude), Python (pi), and agy's AGY_ERROR, which also says not
        # retryable: the full disk is the cause to report.
        cases = (
            ("codex", "Error: failed to write rollout: No space left on device (os error 28)\nexiting"),
            ("claude", "Error: ENOSPC: no space left on device, write"),
            ("grok", "[Error: ENOSPC: no space left on device, write] {\n  errno: -28,\n  code: 'ENOSPC'\n}"),
            ("pi", "OSError: [Errno 28] No space left on device: '/tmp/x'"),
            ("gemini", 'AGY_ERROR: {"short_error":"write failed: no space left on device","retryable":false}'),
        )
        for agent, line in cases:
            with self.subTest(agent=agent):
                self.env["XAGENT_TEST_STDERR"] = line
                out = self.base / f"enospc-{agent}"
                result, meta = self.run_case("pass", agent, out=out)  # XAGENT_TEST_STDERR makes the stub fail
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual((meta["status"], meta["reason"]), ("DROPOUT", "disk_full"))
                self.assertIn(f"xagent: {agent} failed on a full disk: agent.log ends with a no-space-left-on-device error (ENOSPC)", result.stderr)
                self.assertIn("failed on a full disk", (out / "agent.log").read_text())

    def test_given_no_space_words_that_are_not_the_clis_own_error_then_the_failure_keeps_its_own_reason(self):
        # codex logs its tool output: code it read, a no-space line long before the end, and Node's file-watcher ENOSPC.
        cases = (
            'DISK_FULL = re.compile(r"No space left on device|os error 28")\nError: stream disconnected',
            "Error: No space left on device (os error 28)\n" + "later output\n" * 30 + "Error: model overloaded",
            "Error: ENOSPC: System limit for number of file watchers reached, watch '/w'",
        )
        for number, log in enumerate(cases):
            with self.subTest(log=log[:40]):
                self.env["XAGENT_TEST_STDERR"] = log
                result, meta = self.run_case("pass", "codex", out=self.base / f"not-disk-{number}")
                self.assertEqual((meta["status"], meta["reason"]), ("DROPOUT", "process_failed"))
                self.assertNotIn("full disk", result.stderr)

    def load_xagent(self):
        loader = importlib.machinery.SourceFileLoader("xagent_under_test", str(XAGENT))
        xagent = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(xagent)
        return xagent

    def test_given_a_cli_crashes_silently_on_a_full_disk_then_the_dropout_reason_is_disk_full(self):
        # A full disk also swallows the CLI's own error, so the free space after the crash decides. It runs in-process with
        # a full-disk mark no real disk is under, because no test can fill the disk.
        for agent, fallback in (("codex", "process_failed"), ("claude", "execution_error")):
            for full_disk_mb, reason in ((1e12, "disk_full"), (0, fallback)):
                with self.subTest(agent=agent, full_disk_mb=full_disk_mb):
                    xagent = self.load_xagent()
                    xagent.FULL_DISK_MB = full_disk_mb
                    out = self.base / f"silent-{agent}-{reason}"
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with mock.patch.dict(os.environ, {**self.env, "XAGENT_TEST_CASE": "crash"}, clear=True), mock.patch.object(sys, "argv", self.args(out, agent)), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        code = xagent.main()
                    meta = json.loads((out / "meta.json").read_text())
                    self.assertEqual((code, meta["status"], meta["reason"], meta["exit"]), (3, "DROPOUT", reason, 1))
                    self.assertEqual("below the full-disk mark of 1e+12 MiB" in stderr.getvalue(), reason == "disk_full", stderr.getvalue())

    def test_given_xagent_died_without_a_receipt_on_a_full_disk_when_waited_then_the_reason_is_disk_full(self):
        out = self.base / "unrecorded"
        out.mkdir()
        gone = subprocess.Popen(["true"])
        gone.wait()
        (out / "meta.json").write_text(json.dumps({"status": None, "completed": False, "reason": "incomplete", "pid": gone.pid}))
        xagent = self.load_xagent()
        self.assertEqual(xagent.outcome(out, 0), ("DROPOUT", False, "killed"))
        xagent.FULL_DISK_MB = 1e12
        self.assertEqual(xagent.outcome(out, 0), ("DROPOUT", False, "disk_full"))

    def test_given_another_cli_logs_an_agy_error_line_then_its_failure_stays_process_failed(self):
        self.env["XAGENT_TEST_STDERR"] = 'AGY_ERROR: {"short_error":"User location is not supported","retryable":false}'
        result, meta = self.run_case("pass", "codex")  # XAGENT_TEST_STDERR makes the stub fail
        self.assertEqual((meta["status"], meta["reason"]), ("DROPOUT", "process_failed"))

    def relaunch_run(self, name, agent="gemini", delay=0.05, timeout="30", **env):
        """Run xagent with a relaunch delay of `delay` seconds; return (result, receipt, out dir, number of launches)."""
        out, counter = self.base / name, self.base / f"{name}-launches"
        env = {**self.env, "XAGENT_TEST_LAUNCHES": str(counter), **env}
        result = subprocess.run([sys.executable, "-c", FAST_RELAUNCH, str(delay), *self.args(out, agent, timeout=timeout)], env=env, capture_output=True, text=True, timeout=30)
        launches = len(counter.read_text().split()) if counter.exists() else 0
        return result, json.loads((out / "meta.json").read_text()), out, launches

    def test_given_agy_loses_its_startup_race_once_then_it_is_relaunched_and_the_receipt_says_so(self):
        result, meta, out, launches = self.relaunch_run("race-once", XAGENT_TEST_LOSE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((meta["status"], meta["reason"], meta["exit"], meta["launch_retries"], launches), ("PASS", None, 0, 1, 2))
        log = (out / "agent.log").read_text().splitlines()
        self.assertEqual(log[0], LOST_RACE)
        self.assertRegex(log[1], r"^xagent: agy lost its startup race \(launch 1 of 3\); relaunching in [\d.]+s$")
        self.assertEqual(len(log), 2)
        # The lost launch's empty reply was overwritten by the relaunch's.
        self.assertEqual((out / "result.md").read_text().strip(), "Completed.\nSTATUS: PASS")

    def test_given_agy_loses_its_startup_race_every_time_then_it_is_launched_three_times_and_drops_out(self):
        result, meta, out, launches = self.relaunch_run("race-always", XAGENT_TEST_LOSE="99")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual((meta["status"], meta["reason"], meta["exit"], meta["launch_retries"], launches), ("DROPOUT", "process_failed", 1, 2, 3))
        log = (out / "agent.log").read_text()
        self.assertEqual(log.splitlines().count(LOST_RACE), 3)
        self.assertIn("(launch 1 of 3)", log)
        self.assertIn("(launch 2 of 3)", log)
        self.assertNotIn("(launch 3 of 3)", log)

    def test_given_agy_fails_with_another_error_then_it_is_not_relaunched(self):
        for name, line in (("race-other", "error: failed to start conversation: quota exceeded"), ("race-embedded", "wrapper: " + LOST_RACE)):
            with self.subTest(line=line):
                result, meta, out, launches = self.relaunch_run(name, XAGENT_TEST_STDERR=line)
                self.assertEqual((meta["status"], meta["reason"], meta["launch_retries"], launches), ("DROPOUT", "process_failed", 0, 1))
                self.assertNotIn("relaunching", (out / "agent.log").read_text())

    def test_given_an_earlier_launch_lost_the_race_then_only_the_latest_launchs_error_decides_a_relaunch(self):
        result, meta, out, launches = self.relaunch_run("race-then-other", XAGENT_TEST_LOSE="1", XAGENT_TEST_STDERR="error: something else")
        self.assertEqual((meta["status"], meta["reason"], meta["launch_retries"], launches), ("DROPOUT", "process_failed", 1, 2))

    def test_given_agy_declares_the_failure_not_retryable_together_with_the_race_line_then_it_is_not_relaunched(self):
        line = LOST_RACE + '\nAGY_ERROR: {"short_error":"User location is not supported","retryable":false}'
        result, meta, out, launches = self.relaunch_run("race-not-retryable", XAGENT_TEST_STDERR=line)
        self.assertEqual((meta["status"], meta["reason"], meta["launch_retries"], launches), ("DROPOUT", "not_retryable", 0, 1))

    def test_given_a_cancel_while_agy_waits_to_relaunch_then_the_attempt_is_cancelled_and_nothing_launches_again(self):
        out, counter = self.base / "race-cancel", self.base / "race-cancel-launches"
        env = {**self.env, "XAGENT_TEST_LAUNCHES": str(counter), "XAGENT_TEST_LOSE": "99"}
        process = subprocess.Popen([sys.executable, "-c", FAST_RELAUNCH, "30", *self.args(out, "gemini", timeout="60")], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            # xagent logs the pause before it starts, so the signal below lands in the 30-second delay.
            deadline = time.monotonic() + 10
            while "relaunching in" not in ((out / "agent.log").read_text() if (out / "agent.log").exists() else "") and time.monotonic() < deadline:
                time.sleep(0.02)
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)
        meta = json.loads((out / "meta.json").read_text())
        self.assertEqual(process.returncode, 3, stdout + stderr)
        self.assertEqual((meta["status"], meta["reason"], meta["exit"], meta["cancelled"], meta["timed_out"], meta["completed"]), ("DROPOUT", "cancelled", 143, True, False, True))
        self.assertEqual((meta["launch_retries"], len(counter.read_text().split())), (0, 1))

    def test_given_the_deadline_passes_during_the_pause_then_agy_is_not_launched_again_and_the_attempt_times_out(self):
        out, counter = self.base / "race-asleep", self.base / "race-asleep-launches"
        env = {**self.env, "XAGENT_TEST_LAUNCHES": str(counter), "XAGENT_TEST_LOSE": "99"}
        started = time.monotonic()
        process = subprocess.Popen([sys.executable, "-c", FAST_RELAUNCH, "2", *self.args(out, "gemini", timeout="3")], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            # Freeze xagent inside its 2-second pause, as a sleeping computer does. xagent sets its 3-second deadline
            # before it logs the pause, however slowly it started, so 3.5 seconds after the log line the deadline has passed.
            while "relaunching in" not in ((out / "agent.log").read_text() if (out / "agent.log").exists() else "") and time.monotonic() - started < 10:
                time.sleep(0.02)
            process.send_signal(signal.SIGSTOP)
            frozen = time.monotonic()
            while time.monotonic() - frozen < 3.5:
                time.sleep(0.05)
            process.send_signal(signal.SIGCONT)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)
        meta = json.loads((out / "meta.json").read_text())
        self.assertEqual(process.returncode, 3, stdout + stderr)
        self.assertEqual((meta["status"], meta["reason"], meta["exit"], meta["timed_out"], meta["cancelled"], meta["completed"]), ("DROPOUT", "timeout", 124, True, False, True))
        self.assertEqual((meta["launch_retries"], len(counter.read_text().split())), (0, 1))

    def test_given_the_deadline_cannot_cover_the_pause_then_agy_is_not_relaunched(self):
        result, meta, out, launches = self.relaunch_run("race-deadline", delay=60, timeout="5", XAGENT_TEST_LOSE="99")
        self.assertEqual((meta["status"], meta["reason"], meta["timed_out"], meta["launch_retries"], launches), ("DROPOUT", "process_failed", False, 0, 1))
        self.assertLess(meta["seconds"], 5)

    def test_given_another_cli_prints_agys_race_line_then_it_is_not_relaunched(self):
        for agent in ("claude", "codex", "grok", "pi"):
            with self.subTest(agent=agent):
                result, meta, out, launches = self.relaunch_run(f"race-{agent}", agent, XAGENT_TEST_LOSE="1")
                self.assertEqual((meta["status"], meta["launch_retries"], launches), ("DROPOUT", 0, 1))

    def test_given_a_model_and_effort_when_each_adapter_runs_then_its_cli_gets_them_and_the_receipt_records_them(self):
        captured = self.base / "selection-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        for agent, model in SELECTION_MODELS.items():
            for mode in ("ro", "rw"):
                with self.subTest(agent=agent, mode=mode):
                    out = self.base / f"selection-{agent}-{mode}"
                    result, meta = self.run_case("pass", f"{agent}/{model}", out=out, mode=mode, extra=("--effort", "high"))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(meta["status"], "PASS")
                    self.assertEqual((meta["agent"], meta["model"], meta["effort"]), (agent, model, "high"))
                    self.assertNotIn("xagent: no --effort given", result.stderr)
                    args = json.loads(captured.read_text())
                    pairs = list(zip(args, args[1:]))
                    for pair in SELECTION_FLAGS[agent](model, "high"):
                        self.assertIn(pair, pairs)
                    if agent == "pi":
                        self.assertLess(args.index("--model"), args.index("--"))
                        self.assertEqual(args[-1], (out / "prompt.md").read_text())

    def test_given_a_pinned_model_when_the_cli_reports_another_one_then_the_attempt_is_a_dropout(self):
        # A CLI may swap a model the account may not use for its default and still exit 0; its own report decides.
        cases = (
            ("claude/opus", ["claude-sonnet-5-5"], "DROPOUT"),
            ("claude/opus", ["claude-opus-5-5"], "PASS"),
            ("claude/fable", ["claude-fable-5-1", "claude-haiku-5-5"], "PASS"),
            # A context-window suffix, as in the documented 'claude/opus[1m]', is not part of the model's name.
            ("claude/opus[1m]", ["claude-opus-5-5"], "PASS"),
            ("claude/opus[1m]", ["claude-opus-5-5[1m]"], "PASS"),
            ("claude/opus[1m]", ["claude-sonnet-5-5"], "DROPOUT"),
            ("claude/claude-opus-5-5[1m]", ["claude-opus-5-5[1m]"], "PASS"),
            ("grok/magpie/likecode-grok/grok-4.7", ["grok-4.3"], "DROPOUT"),
            ("grok/magpie/likecode-grok/grok-4.7", ["grok-4.7"], "PASS"),
            ("grok/magpie/likecode-grok/grok-4.7", ["grok-4.7", "grok-mini"], "PASS"),
            ("codex/gpt-6.1-sol", ["gpt-6-luna"], "DROPOUT"),
            ("codex/gpt-6.1-sol", ["gpt-6.1-sol"], "PASS"),
            # Nothing to compare: no model was pinned, or the CLI reports none.
            ("claude", ["claude-sonnet-5-5"], "PASS"),
            ("pi/openai/gpt-test-1", None, "PASS"),
        )
        for index, (spec, used, status) in enumerate(cases):
            with self.subTest(spec=spec, used=used):
                self.env["XAGENT_TEST_USAGE"] = json.dumps(used or ["reported-but-unread"])
                result, meta = self.run_case("pass", spec, out=self.base / f"usage-{index}")
                self.assertEqual((meta["status"], meta["resolved_models"]), (status, sorted(used) if used else None))
                if status == "DROPOUT":
                    self.assertEqual((meta["reason"], result.returncode), ("model_mismatch", 3))

    def test_given_no_model_or_effort_when_each_adapter_runs_then_its_cli_keeps_its_own_settings(self):
        captured = self.base / "default-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        for agent in SELECTION_MODELS:
            with self.subTest(agent=agent):
                result, meta = self.run_case("pass", agent, out=self.base / f"default-{agent}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((meta["model"], meta["effort"]), (None, None))
                self.assertIn("xagent: no --effort given", result.stderr)
                args = json.loads(captured.read_text())
                self.assertFalse({"--model", "-m", "--effort", "--reasoning-effort", "--thinking"} & set(args), args)
                self.assertFalse(any("model_reasoning_effort" in arg for arg in args), args)

    def test_given_no_effort_when_usage_fails_after_the_flags_then_no_effort_warning_is_printed(self):
        out = self.base / "busy-out"
        out.mkdir()
        (out / "earlier.txt").write_text("earlier attempt\n")
        result = subprocess.run(self.args(out), env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("out_dir must be empty", result.stderr)
        self.assertNotIn("xagent: no --effort given", result.stderr)

    def test_given_a_malformed_model_or_effort_then_usage_fails_before_any_worker_starts(self):
        captured = self.base / "rejected-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        cases = [(spec, ()) for spec in ("claude/", "claude//x", "claude/a b", "claude/x;rm", "claude/-x", "Claude/x", "unknown/model")]
        cases += [("claude", ("--effort", value)) for value in ("extreme", "XHIGH", "")]
        for index, (spec, extra) in enumerate(cases):
            with self.subTest(spec=spec, extra=extra):
                out = self.base / f"rejected-{index}"
                result = subprocess.run(self.args(out, spec, extra=extra), env=self.env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(out.exists())
                self.assertFalse(captured.exists())

    def test_given_claude_run_when_ephemeral_is_opted_in_then_persistence_is_disabled(self):
        captured = self.base / "claude-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        for mode in ("ro", "rw"):
            for setting in (None, "0", "1"):
                with self.subTest(mode=mode, ephemeral=setting):
                    self.env.pop("XAGENT_EPHEMERAL", None)
                    if setting is not None:
                        self.env["XAGENT_EPHEMERAL"] = setting
                    result, meta = self.run_case("pass", "claude", out=self.base / f"{mode}-{setting}", mode=mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(meta["status"], "PASS")
                    args = json.loads(captured.read_text())
                    self.assertIn("-p", args)
                    self.assertEqual(args.count("--no-session-persistence"), int(setting == "1"))

    def test_given_codex_when_full_access_is_not_requested_then_it_keeps_its_mode_sandbox_and_the_receipt_records_it(self):
        captured = self.base / "sandbox-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        for mode, expected in (("ro", "read-only"), ("rw", "workspace-write")):
            with self.subTest(mode=mode):
                result, meta = self.run_case("pass", "codex", out=self.base / f"sandbox-{mode}", mode=mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                args = json.loads(captured.read_text())
                self.assertEqual(args[args.index("-s") + 1], expected)
                self.assertEqual(meta["sandbox"], expected)

    def test_given_codex_rw_when_full_access_is_requested_then_it_runs_unsandboxed_and_the_receipt_records_it(self):
        captured = self.base / "full-access-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        result, meta = self.run_case("pass", "codex", out=self.base / "full-access", mode="rw", extra=("--full-access",))
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads(captured.read_text())
        self.assertEqual(args[args.index("-s") + 1], "danger-full-access")
        self.assertIn('shell_environment_policy.set.XAGENT_DEPTH="1"', args)
        self.assertEqual((meta["status"], meta["sandbox"]), ("PASS", "danger-full-access"))

    def test_given_full_access_for_anything_but_codex_rw_then_usage_fails_before_any_worker_starts(self):
        captured = self.base / "full-access-rejected-argv.json"
        self.env["XAGENT_TEST_ARGV"] = str(captured)
        cases = [("codex", "ro")] + [(agent, mode) for agent in ("claude", "grok", "gemini", "pi") for mode in ("ro", "rw")]
        for index, (agent, mode) in enumerate(cases):
            with self.subTest(agent=agent, mode=mode):
                out = self.base / f"full-access-rejected-{index}"
                result = subprocess.run(self.args(out, agent, mode=mode, extra=("--full-access",)), env=self.env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("--full-access applies only to codex rw", result.stderr)
                self.assertFalse(out.exists())
                self.assertFalse(captured.exists())

    def test_given_agents_without_a_codex_sandbox_then_the_receipt_records_none(self):
        for agent in ("claude", "grok", "gemini", "pi"):
            for mode in ("ro", "rw"):
                with self.subTest(agent=agent, mode=mode):
                    result, meta = self.run_case("pass", agent, out=self.base / f"no-sandbox-{agent}-{mode}", mode=mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((meta["status"], meta["sandbox"]), ("PASS", None))

    def test_given_no_valid_terminal_verdict_then_result_is_dropout(self):
        for case in ("nonfinal", "quoted", "fenced", "unclosed_fence", "indented", "tab"):
            with self.subTest(case=case):
                result, meta = self.run_case(case)
                self.assertEqual(meta["status"], "DROPOUT")
                self.assertEqual(result.returncode, 3)

    def test_given_json_stdout_has_a_non_object_top_level_then_it_finishes_as_execution_dropout(self):
        for agent in ("claude", "grok"):
            for case in ("json_null", "json_array", "json_number"):
                with self.subTest(agent=agent, case=case):
                    result, meta = self.run_case(case, agent=agent)
                    self.assertEqual(result.returncode, 3, result.stderr)
                    self.assertEqual(meta["status"], "DROPOUT")
                    self.assertEqual(meta["reason"], "execution_error")
                    self.assertIs(meta["completed"], True)
                    self.assertRegex(meta["snapshot_after"], r"^[a-f0-9]{64}$")
                    self.assertEqual(meta["snapshot_before"], meta["snapshot_after"])

    def test_given_json_shape_error_and_readonly_change_then_dropout_keeps_final_snapshot(self):
        result, meta = self.run_case("json_null_changed", agent="grok")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(meta["status"], "DROPOUT")
        self.assertEqual(meta["reason"], "execution_error")
        self.assertIs(meta["completed"], True)
        self.assertIs(meta["changed_workdir"], True)
        self.assertNotEqual(meta["snapshot_before"], meta["snapshot_after"])

    def test_given_a_reader_changes_untracked_content_then_it_cannot_pass(self):
        (self.work / "draft.txt").write_text("original draft\n")
        _, meta = self.run_case("untracked")
        self.assertIs(meta["changed_workdir"], True)
        self.assertNotEqual(meta["status"], "PASS")

    def test_given_existing_staged_content_when_reader_restages_then_change_is_detected(self):
        (self.work / "tracked.txt").write_text("staged before\n")
        self.git("add", "tracked.txt")
        _, meta = self.run_case("staged")
        self.assertIs(meta["changed_workdir"], True)
        self.assertNotEqual(meta["status"], "PASS")

    def test_given_clean_checkout_when_reader_commits_then_head_change_is_detected(self):
        _, meta = self.run_case("commit")
        self.assertIs(meta["changed_workdir"], True)
        self.assertNotEqual(meta["status"], "PASS")

    def test_given_no_git_snapshot_then_unchanged_is_never_claimed(self):
        work = self.base / "no-git"
        work.mkdir()
        _, meta = self.run_case("pass", work=work)
        self.assertIsNone(meta["changed_workdir"])
        self.assertEqual(meta["status"], "BLOCKED")

    def test_given_nested_output_then_runner_artifacts_are_excluded_from_snapshot(self):
        _, meta = self.run_case("pass", out=self.work / "evidence")
        self.assertIs(meta["changed_workdir"], False)

    def test_given_readonly_python_inspection_then_it_creates_no_bytecode_cache(self):
        (self.work / "fixture_module.py").write_text("VALUE = 1\n")
        _, meta = self.run_case("python_read")
        self.assertEqual(meta["status"], "PASS")
        self.assertIs(meta["changed_workdir"], False)
        self.assertFalse((self.work / "__pycache__").exists())

    def wait_case(self, cancel):
        out = self.base / "wait-out"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.base / "ready.sock"))
            server.listen(1)
            server.settimeout(5)
            env = {**self.env, "XAGENT_TEST_CASE": "wait", "XAGENT_TEST_SOCKET": str(self.base / "ready.sock")}
            process = subprocess.Popen(self.args(out, agent="pi", timeout="10" if cancel else "1"), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            pid = None
            try:
                conn, _ = server.accept()
                with conn:
                    pid = json.loads(conn.recv(4096))["pid"]
                # While the worker runs, the receipt holds no verdict, so a reader cannot mistake it for a dropout.
                running = json.loads((out / "meta.json").read_text())
                self.assertEqual((running["status"], running["completed"], running["reason"]), (None, False, "incomplete"))
                if cancel:
                    process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 3, stdout + stderr)
                meta = json.loads((out / "meta.json").read_text())
                self.assertEqual(meta["status"], "DROPOUT")
                self.assertIs(meta["timed_out"], not cancel)
                if cancel:
                    self.assertIs(meta["cancelled"], True)
                state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
                self.assertTrue(not state or state.startswith("Z"), state)
            finally:
                if pid is not None:
                    try: os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                if process.poll() is None:
                    try: os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                process.communicate(timeout=5)

    def test_given_worker_ignores_term_when_deadline_expires_then_it_is_killed_and_recorded(self):
        self.wait_case(cancel=False)

    def test_given_worker_ignores_term_when_parent_is_cancelled_then_it_is_killed_and_recorded(self):
        self.wait_case(cancel=True)

    def test_given_the_computer_sleeps_while_the_worker_hangs_then_the_timeout_still_ends_it_and_seconds_counts_the_sleep(self):
        out = self.base / "asleep-out"
        env = {**self.env, "XAGENT_TEST_CASE": "partial_timeout", "XAGENT_TEST_OUT": str(out)}
        result = subprocess.run([sys.executable, "-c", ASLEEP, *self.args(out, timeout="1")], env=env, capture_output=True, text=True, timeout=15)
        meta = json.loads((out / "meta.json").read_text())
        self.assertEqual((meta["status"], meta["reason"], meta["timed_out"]), ("DROPOUT", "timeout", True), result.stdout + result.stderr)
        self.assertGreaterEqual(meta["seconds"], 1)


    def xagent_wait(self, *args, timeout=20):
        return subprocess.run([str(XAGENT), "wait", *map(str, args)], env=self.env, capture_output=True, text=True, timeout=timeout)

    def test_given_attempts_in_the_background_when_waited_then_each_ends_with_its_receipt_status(self):
        env = {**self.env, "XAGENT_TEST_CASE": "slow"}
        outs = {agent: self.base / f"bg-{agent}" for agent in ("grok", "codex")}
        processes = {agent: subprocess.Popen(self.args(out, agent), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for agent, out in outs.items()}
        try:
            result = self.xagent_wait(*outs.values())
        finally:
            for process in processes.values():
                process.wait(timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertCountEqual(result.stdout.splitlines(), [f"{out.resolve()} status=PASS completed=true reason=null" for out in outs.values()])
        for agent, out in outs.items():
            meta = json.loads((out / "meta.json").read_text())
            self.assertEqual(meta["pid"], processes[agent].pid)

    @contextlib.contextmanager
    def stuck_attempt(self, out):
        """Start a pi attempt whose worker ignores SIGTERM and sleeps, and yield its xagent process once the worker runs."""
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.base / "ready.sock"))
            server.listen(1)
            server.settimeout(5)
            env = {**self.env, "XAGENT_TEST_CASE": "wait", "XAGENT_TEST_SOCKET": str(self.base / "ready.sock")}
            process = subprocess.Popen(self.args(out, agent="pi"), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            worker = None
            try:
                conn, _ = server.accept()
                with conn:
                    worker = json.loads(conn.recv(4096))["pid"]
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                if worker is not None:
                    try: os.killpg(worker, signal.SIGKILL)
                    except ProcessLookupError: pass

    def test_given_xagent_is_killed_mid_run_when_waited_then_it_is_a_dropout_and_a_timeout_reports_running_first(self):
        out = self.base / "killed-out"
        with self.stuck_attempt(out) as process:
            running = self.xagent_wait("--timeout", "5", out)
            self.assertEqual(running.returncode, 124, running.stdout + running.stderr)
            self.assertEqual(running.stdout, f"{out.resolve()} status=null completed=false reason=running\n")
            process.kill()
            process.wait(timeout=5)
            killed = self.xagent_wait(out)
            self.assertEqual(killed.returncode, 3, killed.stdout + killed.stderr)
            self.assertEqual(killed.stdout, f"{out.resolve()} status=DROPOUT completed=false reason=killed\n")

    def test_given_the_computer_sleeps_while_an_attempt_runs_when_waited_with_a_timeout_then_the_timeout_still_ends_the_wait(self):
        out = self.base / "asleep-wait-out"
        with self.stuck_attempt(out):
            running = subprocess.run([sys.executable, "-c", ASLEEP, str(XAGENT), "wait", "--timeout", "5", str(out)], env=self.env, capture_output=True, text=True, timeout=20)
            self.assertEqual(running.returncode, 124, running.stdout + running.stderr)
            self.assertEqual(running.stdout, f"{out.resolve()} status=null completed=false reason=running\n")

    def test_given_xagent_is_killed_and_its_launcher_has_not_reaped_it_when_waited_then_it_is_a_dropout(self):
        out = self.base / "zombie-out"
        with self.stuck_attempt(out) as process:
            process.kill()
            killed = self.xagent_wait("--timeout", "5", out)
            self.assertEqual(killed.returncode, 3, killed.stdout + killed.stderr)
            self.assertEqual(killed.stdout, f"{out.resolve()} status=DROPOUT completed=false reason=killed\n")
            # Still unreaped after the wait, so the wait saw a zombie rather than a gone process.
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True).stdout
            self.assertTrue(state.lstrip().startswith("Z"), state)

    def test_given_xagent_records_its_outcome_and_exits_while_wait_checks_it_when_waited_then_that_outcome_is_reported(self):
        # No real process can be scheduled between wait's receipt read and its process check, so this runs wait's check in-process.
        loader = importlib.machinery.SourceFileLoader("xagent_under_test", str(XAGENT))
        xagent = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(xagent)
        out = self.base / "race-out"
        out.mkdir()
        xagent.write_meta(out, {"status": None, "completed": False, "reason": None, "pid": os.getpid()})

        def records_pass_then_exits(pid):
            xagent.write_meta(out, {"status": "PASS", "completed": True, "reason": None, "pid": pid})
            return False

        xagent.alive = records_pass_then_exits
        self.assertEqual(xagent.outcome(out, 0), ("PASS", True, None))

    def test_given_a_run_that_never_wrote_a_receipt_when_waited_with_the_shortest_timeout_then_the_first_call_reports_not_started(self):
        out = self.base / "usage-error-out"
        usage = subprocess.run(self.args(out, extra=("--effort", "huge")), env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(usage.returncode, 2)
        result = self.xagent_wait("--timeout", "5", out)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"{out.resolve()} status=null completed=false reason=not_started\n")

    def test_given_an_out_dir_that_is_not_a_directory_when_waited_then_it_is_unreadable_and_others_still_end(self):
        result = self.xagent_wait(self.brief, self.base / "never-started")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"{self.brief.resolve()} status=null completed=false reason=unreadable", f"{(self.base / 'never-started').resolve()} status=null completed=false reason=not_started"])

    def test_given_a_malformed_wait_timeout_then_usage_fails(self):
        for value in ("0", "-1", "4", "nan"):
            with self.subTest(value=value):
                result = self.xagent_wait("--timeout", value, self.base)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
