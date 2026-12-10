"""Tests for scripts/papercuts.py. Each test runs the CLI as a subprocess against a fresh temporary store."""

import fcntl
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "papercuts.py"
ID_RE = re.compile(r"O-\d{8}T\d{6}Z-[0-9a-f]{12}")
TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"
OPEN_FIELDS = {"id", "title", "severity", "status", "created_at", "seen"}
CLOSED_FIELDS = OPEN_FIELDS | {"closed_at", "outcome", "note"}
FIXED_ID = "O-20260102T030405Z-0123456789ab"
SKIP_AS_ROOT = unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
# Runs `add` with new_id patched, so a test can place a file where the new record would go.
# With "skip-check", the id-in-use check also sees nothing, as if the file appeared after it.
PATCHED_ADD = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, sys.argv[1])
    import papercuts
    papercuts.new_id = lambda now: sys.argv[2]
    if sys.argv[3] == "skip-check":
        papercuts.Store.entries_by_id = lambda self: {}
    sys.exit(papercuts.main(sys.argv[4:]))
    """
)
# Runs the CLI with its clock fixed at the UTC timestamp in argv[2].
FIXED_CLOCK = textwrap.dedent(
    """
    import sys
    from datetime import datetime, timezone
    sys.path.insert(0, sys.argv[1])
    import papercuts
    fixed = datetime.strptime(sys.argv[2], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    papercuts.datetime = Clock
    sys.exit(papercuts.main(sys.argv[3:]))
    """
)


def split_record(text):
    assert text.startswith("---\n"), text
    end = text.index("\n---\n", 3)
    return json.loads(text[4 : end + 1]), text[end + 5 :]


def join_record(meta, body):
    return f"---\n{json.dumps(meta, indent=2)}\n---\n{body}"


def stamp(moment):
    return moment.strftime(TIMESTAMP)


def load_cli_module():
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("papercuts_cli", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = self.tmp / "store"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PAPERCUTS_")}
        self.env.update(PAPERCUTS_HOME=str(self.store), PYTHONDONTWRITEBYTECODE="1")
        self.expire_now = dict(self.env, PAPERCUTS_EXPIRE_DAYS="0")

    def check_result(self, proc, code, what):
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.returncode, code, f"{what}: stdout={proc.stdout!r} stderr={proc.stderr!r}")
        for line in proc.stderr.splitlines():
            self.assertRegex(line, r"^papercuts: (warning|error): \S")
        errors = [line for line in proc.stderr.splitlines() if line.startswith("papercuts: error: ")]
        self.assertEqual(len(errors), 0 if code == 0 else 1, proc.stderr)
        return proc

    def cli(self, *args, code=0, env=None, python_flags=()):
        proc = subprocess.run(
            [sys.executable, *python_flags, str(SCRIPT), *args],
            env=self.env if env is None else env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return self.check_result(proc, code, args)

    def add(self, title, *extra, observation=None, cost=None, evidence=None):
        proc = self.cli(
            "add",
            "--title", title,
            "--observation", observation or f"Observed: {title}.",
            "--cost", cost or "Ten minutes of reruns.",
            "--evidence", evidence or "`make test` failed with exit code 2.",
            *extra,
        )
        record_id = proc.stdout.strip()
        self.assertRegex(record_id, rf"^{ID_RE.pattern}$")
        return record_id

    def add_patched(self, mode, code):
        proc = subprocess.run(
            [sys.executable, "-B", "-c", PATCHED_ADD, str(SCRIPT.parent), FIXED_ID, mode,
             "add", "--title", "Same title", "--observation", "o", "--cost", "c", "--evidence", "e"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return self.check_result(proc, code, f"add with a fixed id ({mode})")

    def cli_at(self, moment, *args, code=0):
        proc = subprocess.run(
            [sys.executable, "-B", "-c", FIXED_CLOCK, str(SCRIPT.parent), moment, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return self.check_result(proc, code, f"{args} at {moment}")

    def path(self, record_id):
        paths = list(self.store.glob(f"*/{record_id}-*.md"))
        self.assertEqual(len(paths), 1, paths)
        return paths[0]

    def record(self, record_id):
        return split_record(self.path(record_id).read_text(encoding="utf-8"))

    def rewrite(self, record_id, **fields):
        path = self.path(record_id)
        meta, body = split_record(path.read_text(encoding="utf-8"))
        meta.update(fields)
        path.write_text(join_record(meta, body), encoding="utf-8")

    def ids(self, *flags, env=None):
        out = self.cli("list", *flags, env=env).stdout
        return [line.split()[0] for line in out.splitlines()]

    def snapshot(self):
        return {path: path.read_bytes() for path in self.store.glob("*/*.md") if path.is_file()}


class AddTest(CliTest):
    def test_add_writes_record(self):
        record_id = self.add("Slow `cargo check` in CI!", "--remedy", "Cache the target directory.")
        path = self.path(record_id)
        self.assertEqual(path.parent, self.store / "open")
        self.assertEqual(path.name, f"{record_id}-slow-cargo-check-in-ci.md")
        meta, body = self.record(record_id)
        self.assertEqual(set(meta), OPEN_FIELDS)
        self.assertEqual(meta["id"], record_id)
        self.assertEqual(meta["title"], "Slow `cargo check` in CI!")
        self.assertEqual(meta["severity"], "medium")
        self.assertEqual(meta["status"], "open")
        self.assertEqual(meta["seen"], [meta["created_at"]])
        created = datetime.strptime(meta["created_at"], TIMESTAMP)
        self.assertEqual(record_id[2:18], created.strftime("%Y%m%dT%H%M%SZ"))
        headings = re.findall(r"^## (.+)$", body, re.M)
        self.assertEqual(headings, ["Observation", "Cost", "Evidence", "Likely remedy", "Occurrences"])
        self.assertIn("\n## Likely remedy\n\nCache the target directory.\n", body)

    def test_text_is_stored_verbatim(self):
        observation = "    indented first line\n\n```\n## Build log\nmissing-tool\n```\n"
        cost = "Two reruns.  \n"
        evidence = "\tcargo test -p core\n"
        remedy = "  Pin the toolchain.\n\n"
        record_id = self.add(
            "Two\n  line   title", "--remedy", remedy, observation=observation, cost=cost, evidence=evidence
        )
        meta, body = self.record(record_id)
        self.assertEqual(meta["title"], "Two line title")
        for heading, text in (("Observation", observation), ("Cost", cost), ("Evidence", evidence), ("Likely remedy", remedy)):
            self.assertIn(f"\n## {heading}\n\n{text}\n", body)

    def test_remedy_is_optional_and_severity_is_kept(self):
        record_id = self.add("No remedy", "--severity", "high")
        meta, body = self.record(record_id)
        self.assertEqual(meta["severity"], "high")
        headings = re.findall(r"^## (.+)$", body, re.M)
        self.assertEqual(headings, ["Observation", "Cost", "Evidence", "Occurrences"])

    def test_required_fields(self):
        full = {"--title": "T", "--observation": "O", "--cost": "C", "--evidence": "E"}
        for flag in full:
            with self.subTest(missing=flag):
                args = [part for key, value in full.items() if key != flag for part in (key, value)]
                self.cli("add", *args, code=2)
            with self.subTest(empty=flag):
                args = [part for key, value in full.items() for part in (key, " \n" if key == flag else value)]
                self.cli("add", *args, code=2)
        args = [part for item in full.items() for part in item]
        self.cli("add", *args, "--remedy", "  ", code=2)
        self.cli("add", *args, "--severity", "urgent", code=2)
        self.assertEqual(list(self.store.glob("*/*.md")), [])

    def test_default_store_location(self):
        env = {k: v for k, v in self.env.items() if k != "PAPERCUTS_HOME"}
        env["HOME"] = str(self.tmp)
        proc = self.cli("add", "--title", "T", "--observation", "O", "--cost", "C", "--evidence", "E", env=env)
        record_id = proc.stdout.strip()
        self.assertEqual(len(list((self.tmp / ".agents" / "papercuts" / "open").glob(f"{record_id}-*.md"))), 1)

    def test_runs_on_the_standard_library_alone(self):
        isolated = ("-I", "-S")
        proc = self.cli("add", "--title", "T", "--observation", "O", "--cost", "C", "--evidence", "E",
                        python_flags=isolated)
        record_id = proc.stdout.strip()
        self.cli("recur", record_id, "--note", "again", python_flags=isolated)
        self.assertEqual(self.cli("list", python_flags=isolated).stdout.split()[:2], [record_id, "2x"])


class RecurTest(CliTest):
    def test_recur_counts_sightings_and_notes(self):
        record_id = self.add("Flaky lock")
        out = self.cli("recur", record_id, "--note", "Again in\nthe nightly   job.").stdout
        self.assertEqual(out, f"{record_id}  2x  medium  Flaky lock\n")
        self.cli("recur", record_id)
        meta, body = self.record(record_id)
        self.assertEqual(len(meta["seen"]), 3)
        self.assertEqual(meta["seen"][0], meta["created_at"])
        occurrences = body.split("\n## Occurrences\n", 1)[1]
        lines = [line for line in occurrences.splitlines() if line.strip()]
        self.assertEqual(lines, [f"- {meta['seen'][1]}: Again in the nightly job."])

    def test_recur_after_the_clock_goes_back(self):
        record_id = self.cli_at("2026-03-01T00:00:00Z", "add", "--title", "T", "--observation", "O",
                                "--cost", "C", "--evidence", "E").stdout.strip()
        out = self.cli_at("2026-02-28T23:59:59Z", "recur", record_id, "--note", "repeated").stdout
        self.assertEqual(out.split()[:2], [record_id, "2x"])
        self.cli_at("2026-02-28T23:59:59Z", "show", record_id)
        meta, body = self.record(record_id)
        self.assertEqual(meta["seen"], ["2026-03-01T00:00:00Z", "2026-03-01T00:00:00Z"])
        self.assertIn("\n- 2026-03-01T00:00:00Z: repeated\n", body)
        self.assertEqual(self.ids(), [record_id])

    def test_recur_before_close_is_kept_in_the_closed_copy(self):
        record_id = self.add("Recurred, then closed")
        self.cli("recur", record_id, "--note", "Seen again before the fix.")
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Fixed.")
        meta, body = self.record(record_id)
        self.assertEqual((self.path(record_id).parent, len(meta["seen"])), (self.store / "closed", 2))
        self.assertIn(f"- {meta['seen'][1]}: Seen again before the fix.", body)

    def test_recur_rejects_unknown_invalid_and_closed(self):
        record_id = self.add("Will close")
        self.cli("recur", "O-20260101T000000Z-000000000000", code=2)
        self.cli("recur", "not-an-id", code=2)
        self.cli("recur", record_id, "--note", " ", code=2)
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Fixed upstream.")
        self.cli("recur", record_id, code=2)
        meta, _ = self.record(record_id)
        self.assertEqual(len(meta["seen"]), 1)


class ListTest(CliTest):
    def test_due_filter(self):
        once = self.add("Seen once")
        high = self.add("Marked high", "--severity", "high")
        twice = self.add("Seen twice", "--severity", "low")
        self.cli("recur", twice)
        self.assertEqual(self.ids(), [high, twice])
        self.assertEqual(self.ids("--all"), [high, once, twice])
        self.assertEqual(self.ids("--closed"), [])
        self.cli("list", "--all", "--closed", code=2)

    def test_list_line_and_order(self):
        low = self.add("Low, seen three times", "--severity", "low")
        medium = self.add("Medium, seen twice")
        high = self.add("High", "--severity", "high")
        for record_id in (low, low, medium):
            self.cli("recur", record_id)
        out = self.cli("list").stdout.splitlines()
        self.assertEqual(
            out,
            [
                f"{high}  1x  high    High",
                f"{medium}  2x  medium  Medium, seen twice",
                f"{low}  3x  low     Low, seen three times",
            ],
        )

    def test_match_searches_title_and_body_ignoring_case(self):
        build = self.add(
            "Build failure",
            observation="The build failed:\n\n```\n## Build log\nmissing-tool: not found\n```\n",
            evidence="BuildKit cache key changed.",
        )
        toolchain = self.add("Wrong toolchain", cost="Rebuilt on the stable channel.")
        self.cli("recur", toolchain, "--note", "Seen in the release job.")
        self.assertEqual(self.ids("--all", "--match", "BUILD FAILURE"), [build])
        self.assertEqual(self.ids("--all", "--match", "Missing-Tool"), [build])
        self.assertEqual(self.ids("--all", "--match", "buildkit"), [build])
        self.assertEqual(self.ids("--all", "--match", "STABLE CHANNEL"), [toolchain])
        self.assertEqual(self.ids("--all", "--match", "release job"), [toolchain])
        self.assertEqual(self.ids("--all", "--match", "no such text"), [])
        self.assertEqual(self.ids("--match", "missing-tool"), [])
        self.cli("close", toolchain, "--outcome", "dismissed", "--note", "One-off.")
        self.assertEqual(self.ids("--closed", "--match", "TOOLCHAIN"), [toolchain])
        self.assertEqual(self.ids("--closed", "--match", "missing-tool"), [])


class ExpiryTest(CliTest):
    def test_zero_days_expires_open_records_seen_once(self):
        once = self.add("Seen once")
        high = self.add("High", "--severity", "high")
        twice = self.add("Seen twice")
        self.cli("recur", twice)
        self.assertEqual(self.ids("--all", env=self.expire_now), [high, twice])
        self.assertEqual(self.path(once).parent, self.store / "closed")
        meta, _ = self.record(once)
        self.assertEqual(set(meta), CLOSED_FIELDS)
        self.assertEqual(meta["status"], "closed")
        self.assertEqual(meta["outcome"], "expired")
        datetime.strptime(meta["closed_at"], TIMESTAMP)
        self.assertEqual(self.ids("--closed", env=self.expire_now), [once])

    def test_every_command_sweeps_first(self):
        record_id = self.add("Seen once")
        out = self.cli("show", record_id, env=self.expire_now).stdout
        self.assertEqual(split_record(out)[0]["outcome"], "expired")
        self.assertEqual(self.path(record_id).parent, self.store / "closed")
        other = self.add("Another")
        self.cli("recur", other, env=self.expire_now, code=2)
        self.assertEqual(self.path(other).parent, self.store / "closed")

    def test_default_window_is_thirty_days(self):
        old = self.add("Old")
        recent = self.add("Recent")
        old_twice = self.add("Old but seen twice")
        now = datetime.now(timezone.utc)

        def ago(days):
            return stamp(now - timedelta(days=days))

        self.rewrite(old, created_at=ago(31), seen=[ago(31)])
        self.rewrite(recent, created_at=ago(29), seen=[ago(29)])
        self.rewrite(old_twice, created_at=ago(90), seen=[ago(90), ago(60)])
        self.assertEqual(self.ids("--all"), [old_twice, recent])
        self.assertEqual(self.ids("--closed"), [old])

    def test_a_sighting_exactly_thirty_days_old_expires(self):
        at_window = self.add("Thirty days old")
        inside = self.add("One second inside the window")
        self.rewrite(at_window, created_at="2026-01-01T00:00:00Z", seen=["2026-01-01T00:00:00Z"])
        self.rewrite(inside, created_at="2026-01-01T00:00:01Z", seen=["2026-01-01T00:00:01Z"])
        out = self.cli_at("2026-01-31T00:00:00Z", "list", "--all").stdout
        self.assertEqual([line.split()[0] for line in out.splitlines()], [inside])
        meta, _ = self.record(at_window)
        self.assertEqual((meta["outcome"], meta["closed_at"]), ("expired", "2026-01-31T00:00:00Z"))

    def test_expiry_skips_a_record_with_a_second_file(self):
        record_id = self.add("Blocked expiry")
        source = self.path(record_id)
        (self.store / "closed" / source.name).write_text("occupied\n", encoding="utf-8")
        before = source.read_bytes()
        proc = self.cli("list", "--all", env=self.expire_now)
        self.assertEqual(proc.stdout.split()[0], record_id)
        self.assertEqual(len(proc.stderr.splitlines()), 1, proc.stderr)
        self.assertIn(f"record {record_id} has more than one file", proc.stderr)
        self.assertIn(str(source), proc.stderr)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual((self.store / "closed" / source.name).read_text(encoding="utf-8"), "occupied\n")

    @SKIP_AS_ROOT
    def test_expiry_failure_does_not_block_other_records(self):
        medium = self.add("Cannot be archived")
        high = self.add("High", "--severity", "high")
        before = self.path(medium).read_bytes()
        closed_dir = self.store / "closed"
        closed_dir.chmod(0o500)
        self.addCleanup(closed_dir.chmod, 0o700)
        proc = self.cli("list", "--all", env=self.expire_now)
        self.assertEqual([line.split()[0] for line in proc.stdout.splitlines()], [high, medium])
        self.assertIn(f"cannot expire {self.path(medium)}", proc.stderr)
        self.assertIn("High", self.cli("show", high, env=self.expire_now).stdout)
        closed_dir.chmod(0o700)
        self.assertEqual(self.path(medium).parent, self.store / "open")
        self.assertEqual(self.path(medium).read_bytes(), before)
        self.assertEqual(list(closed_dir.iterdir()), [])

    def test_invalid_expire_days(self):
        for value in ("-1", "ten", "1.5", " 3"):
            with self.subTest(value=value):
                self.cli("list", env=dict(self.env, PAPERCUTS_EXPIRE_DAYS=value), code=2)


class CloseTest(CliTest):
    def test_fixed_and_dismissed(self):
        for outcome in ("fixed", "dismissed"):
            with self.subTest(outcome=outcome):
                record_id = self.add(f"To be {outcome}")
                before = self.record(record_id)
                out = self.cli("close", record_id, "--outcome", outcome, "--note", "Reason.").stdout
                self.assertEqual(out, f"{record_id} closed: {outcome}\n")
                self.assertEqual(self.path(record_id).parent, self.store / "closed")
                meta, body = self.record(record_id)
                self.assertEqual(set(meta), CLOSED_FIELDS)
                self.assertEqual((meta["status"], meta["outcome"], meta["note"]), ("closed", outcome, "Reason."))
                self.assertEqual({k: meta[k] for k in ("id", "title", "severity", "created_at", "seen")},
                                 {k: before[0][k] for k in ("id", "title", "severity", "created_at", "seen")})
                self.assertEqual(body, before[1])
                datetime.strptime(meta["closed_at"], TIMESTAMP)
                self.assertNotIn(record_id, self.ids("--all"))
                self.assertIn(record_id, self.ids("--closed"))

    def test_instruction_keeps_target_and_exact_text(self):
        record_id = self.add("Needs a standing rule")
        text = "    Quote paths in zsh commands.\n    Use arrays for multi-line output.\n"
        env = dict(self.env, HOME=str(self.tmp))
        self.cli("close", record_id, "--outcome", "instruction", "--target", "~/AGENTS.md", "--note", text, env=env)
        meta, _ = self.record(record_id)
        self.assertEqual(set(meta), CLOSED_FIELDS | {"target"})
        self.assertEqual(meta["outcome"], "instruction")
        self.assertEqual(meta["target"], str(self.tmp / "AGENTS.md"))
        self.assertEqual(meta["note"], text)

    def test_target_rule_and_bad_input(self):
        record_id = self.add("Still open")
        self.cli("close", record_id, "--outcome", "instruction", "--note", "Rule.", code=2)
        self.cli("close", record_id, "--outcome", "instruction", "--note", "Rule.", "--target", " ", code=2)
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Done.", "--target", "AGENTS.md", code=2)
        self.cli("close", record_id, "--outcome", "dismissed", "--note", "No.", "--target", "AGENTS.md", code=2)
        self.cli("close", record_id, "--outcome", "expired", "--note", "Old.", code=2)
        self.cli("close", record_id, "--outcome", "fixed", code=2)
        self.cli("close", record_id, "--outcome", "fixed", "--note", "  ", code=2)
        self.cli("close", "O-20260101T000000Z-000000000000", "--outcome", "fixed", "--note", "x", code=2)
        self.assertEqual(self.path(record_id).parent, self.store / "open")
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Done.")
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Again.", code=2)

    def test_show_prints_the_file(self):
        record_id = self.add("Shown")
        self.assertEqual(self.cli("show", record_id).stdout, self.path(record_id).read_text(encoding="utf-8"))
        self.cli("show", "O-20260101T000000Z-000000000000", code=2)


class RecoveryTest(CliTest):
    def interrupt_after_publishing(self, record_id, *close_args, env=None):
        """Close or expire a record, then restore the open copy as a crash before its removal would."""
        open_path = self.path(record_id)
        saved = open_path.read_bytes()
        self.cli(*close_args, env=env)
        closed_path = self.path(record_id)
        open_path.write_bytes(saved)
        return open_path, closed_path

    def test_interrupted_close_is_finished(self):
        record_id = self.add("Interrupted close")
        open_path, closed_path = self.interrupt_after_publishing(
            record_id, "close", record_id, "--outcome", "fixed", "--note", "Done."
        )
        closed_bytes = closed_path.read_bytes()
        proc = self.cli("list", "--all")
        self.assertEqual((proc.stdout, proc.stderr), ("", ""))
        self.assertFalse(open_path.exists())
        self.assertEqual(closed_path.read_bytes(), closed_bytes)
        self.assertEqual(split_record(self.cli("show", record_id).stdout)[0]["outcome"], "fixed")

    def test_interrupted_expiry_is_finished(self):
        record_id = self.add("Interrupted expiry")
        open_path, closed_path = self.interrupt_after_publishing(record_id, "list", env=self.expire_now)
        proc = self.cli("show", record_id)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(split_record(proc.stdout)[0]["outcome"], "expired")
        self.assertFalse(open_path.exists())

    @SKIP_AS_ROOT
    def test_close_interrupted_by_a_filesystem_error(self):
        record_id = self.add("Read-only open directory")
        open_dir = self.store / "open"
        open_dir.chmod(0o500)
        self.addCleanup(open_dir.chmod, 0o700)
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Done.", code=1)
        open_dir.chmod(0o700)
        self.assertEqual(len(list(self.store.glob(f"*/{record_id}-*.md"))), 2)
        self.assertEqual(self.ids("--all"), [])
        meta, _ = self.record(record_id)
        self.assertEqual((self.path(record_id).parent, meta["outcome"]), (self.store / "closed", "fixed"))
        self.cli("recur", record_id, code=2)

    def test_conflicting_copies_are_kept_with_a_warning(self):
        def title(meta, body):
            meta["title"] = "Conflict, edited after the close"
            return meta, body

        def body_only(meta, body):
            return meta, body.replace("## Cost\n\n", "## Cost\n\nEdited after the close. ")

        def seen_only(meta, body):
            meta["seen"].append("2099-01-01T00:00:00Z")
            return meta, body

        for edit in (title, body_only, seen_only):
            with self.subTest(edit=edit.__name__):
                self.assert_conflict_is_kept(edit)

    def assert_conflict_is_kept(self, edit):
        record_id = self.add("Conflict")
        open_path, closed_path = self.interrupt_after_publishing(
            record_id, "close", record_id, "--outcome", "fixed", "--note", "Done."
        )
        meta, body = edit(*split_record(open_path.read_text(encoding="utf-8")))
        open_path.write_text(join_record(meta, body), encoding="utf-8")
        before = self.snapshot()
        proc = self.cli("list", "--all", env=self.expire_now)
        self.assertIn(record_id, proc.stdout.split())
        warnings = [line for line in proc.stderr.splitlines() if record_id in line]
        self.assertEqual(len(warnings), 1, proc.stderr)
        self.assertIn(str(open_path), warnings[0])
        self.assertIn(str(closed_path), warnings[0])
        self.cli("show", record_id, code=2)
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Again.", code=2)
        self.assertEqual(self.snapshot(), before)


class NoOverwriteTest(CliTest):
    def test_add_with_a_free_id_succeeds(self):
        self.assertEqual(self.add_patched("check", code=0).stdout, f"{FIXED_ID}\n")
        self.assertEqual(self.path(FIXED_ID).name, f"{FIXED_ID}-same-title.md")

    def test_add_refuses_an_existing_file(self):
        for mode in ("check", "skip-check"):
            with self.subTest(mode=mode):
                (self.store / "open").mkdir(parents=True, exist_ok=True)
                existing = self.store / "open" / f"{FIXED_ID}-same-title.md"
                existing.write_text("sentinel\n", encoding="utf-8")
                proc = self.add_patched(mode, code=2)
                self.assertIn("papercuts: error: ", proc.stderr)
                self.assertEqual(existing.read_text(encoding="utf-8"), "sentinel\n")
                self.assertEqual([p.name for p in self.store.glob("*/*") if p.is_file()], [existing.name])

    def test_add_refuses_an_id_in_use(self):
        (self.store / "closed").mkdir(parents=True)
        existing = self.store / "closed" / f"{FIXED_ID}-other-title.md"
        existing.write_text("sentinel\n", encoding="utf-8")
        self.add_patched("check", code=2)
        self.assertEqual(existing.read_text(encoding="utf-8"), "sentinel\n")
        self.assertEqual(list((self.store / "open").iterdir()), [])

    def test_create_file_never_replaces(self):
        cli = load_cli_module()
        directory = self.tmp / "direct"
        directory.mkdir()
        target = directory / "record.md"
        target.write_text("sentinel\n", encoding="utf-8")
        with self.assertRaises(cli.PapercutError):
            cli.create_file(target, "new content\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel\n")
        self.assertEqual([p.name for p in directory.iterdir()], ["record.md"])
        cli.create_file(directory / "fresh.md", "fresh\n")
        self.assertEqual((directory / "fresh.md").read_text(encoding="utf-8"), "fresh\n")

    def test_close_refuses_an_occupied_destination(self):
        record_id = self.add("Will collide")
        source = self.path(record_id)
        before = source.read_text(encoding="utf-8")
        occupied = self.store / "closed" / source.name
        occupied.write_text("sentinel\n", encoding="utf-8")
        self.cli("close", record_id, "--outcome", "fixed", "--note", "Done.", code=2)
        self.assertEqual(occupied.read_text(encoding="utf-8"), "sentinel\n")
        self.assertEqual(source.read_text(encoding="utf-8"), before)


class MalformedTest(CliTest):
    def make_variants(self, good):
        """Write malformed copies of record `good` into open/ and return {label: (id, path, bytes)}."""
        meta, body = self.record(good)
        open_dir = self.store / "open"
        numbers = iter(range(1, 100))
        variants = {}
        long_ago = "2000-01-01T00:00:00Z"
        a_bit_later = "2000-01-02T00:00:00Z"

        def write(label, content):
            record_id = f"O-20000101T000000Z-{next(numbers):012x}"
            if callable(content):
                content = content(record_id)
            if isinstance(content, str):
                content = content.encode("utf-8")
            path = open_dir / f"{record_id}-{label}.md"
            path.write_bytes(content)
            variants[label] = (record_id, path, content)

        def changed(changes=None, new_body=None, drop=()):
            def build(record_id):
                fields = dict(meta, id=record_id, severity="medium", created_at=long_ago, seen=[long_ago])
                fields.update(changes or {})
                for key in drop:
                    del fields[key]
                return join_record(fields, body if new_body is None else new_body)

            return build

        def duplicate_seen(record_id):
            fields = dict(meta, id=record_id, severity="medium", created_at=long_ago, seen=[long_ago, a_bit_later])
            header = json.dumps(fields, indent=2)
            header = header[: -len("\n}")] + f',\n  "seen": ["{long_ago}"]\n}}'
            return f"---\n{header}\n---\n{body}"

        write("list-severity", changed({"severity": ["high"]}))
        write("null-seen", changed({"seen": None}))
        write("number-title", changed({"title": 42}))
        write("list-status", changed({"status": ["open"]}))
        write("closed-status", changed({"status": "closed"}))
        write("extra-field", changed({"extra": 1}))
        write("missing-field", changed(drop=("severity",)))
        write("impossible-date", changed({"created_at": "2026-02-30T00:00:00Z", "seen": ["2026-02-30T00:00:00Z"]}))
        write("loose-date", changed({"created_at": "2026-1-5T1:2:3Z", "seen": ["2026-1-5T1:2:3Z"]}))
        write("first-sighting", changed({"created_at": a_bit_later}))
        write("unordered-seen", changed({"created_at": a_bit_later, "seen": [a_bit_later, long_ago]}))
        write("duplicate-key", duplicate_seen)
        write("no-header", "## Observation\n\nNo header.\n")
        write("unclosed-header", "---\n{\n")
        write("invalid-json", '---\n{"id": \n---\n')
        write("not-an-object", "---\n[1, 2]\n---\n")
        write("not-utf8", b"---\n\xff\xfe\n---\n")
        bad_name = open_dir / "notes.md"
        bad_name.write_text(self.path(good).read_text(encoding="utf-8"), encoding="utf-8")
        variants["bad-name"] = (None, bad_name, bad_name.read_bytes())
        return variants

    def test_malformed_records_are_skipped_with_a_warning(self):
        good = self.add("Good record", "--severity", "high")
        variants = self.make_variants(good)
        proc = self.cli("list", "--all")
        self.assertEqual([line.split()[0] for line in proc.stdout.splitlines()], [good])
        warnings = proc.stderr.splitlines()
        self.assertEqual(len(warnings), len(variants), proc.stderr)
        for label, (_, path, _) in variants.items():
            with self.subTest(label=label):
                self.assertEqual(sum(f"cannot read {path}:" in line for line in warnings), 1, proc.stderr)

    def test_malformed_records_are_never_expired_or_changed(self):
        good = self.add("Good record", "--severity", "high")
        variants = self.make_variants(good)
        self.cli("list", "--all", env=self.expire_now)
        for label in ("duplicate-key", "first-sighting", "unordered-seen", "impossible-date"):
            record_id, path, content = variants[label]
            with self.subTest(label=label):
                for args in (
                    ["show", record_id],
                    ["recur", record_id, "--note", "x"],
                    ["close", record_id, "--outcome", "fixed", "--note", "x"],
                ):
                    proc = self.cli(*args, code=2, env=self.expire_now)
                    error = proc.stderr.splitlines()[-1]
                    warning = next(line for line in proc.stderr.splitlines() if str(path) in line and line != error)
                    self.assertEqual(error.removeprefix("papercuts: error: "), warning.removeprefix("papercuts: warning: "))
                    self.assertTrue(error.startswith(f"papercuts: error: cannot read {path}: "), error)
        for label, (_, path, content) in variants.items():
            with self.subTest(label=label):
                self.assertEqual(path.read_bytes(), content)
        self.assertEqual(list((self.store / "closed").iterdir()), [])

    def test_a_malformed_record_does_not_block_other_commands(self):
        good = self.add("Good record")
        self.make_variants(good)
        self.assertIn("Good record", self.cli("show", good).stdout)
        self.cli("recur", good, "--note", "Still works.")
        other = self.add("Added next to malformed records")
        self.assertEqual(self.ids(), [good])
        self.cli("close", other, "--outcome", "dismissed", "--note", "Fine.")

    def test_malformed_closed_record(self):
        record_id = self.add("Closed record")
        self.cli("close", record_id, "--outcome", "instruction", "--target", "/x/AGENTS.md", "--note", "Rule.")
        self.rewrite(record_id, outcome=["fixed"])
        path = self.path(record_id)
        proc = self.cli("list", "--closed")
        self.assertEqual(proc.stdout, "")
        self.assertIn(str(path), proc.stderr)
        self.cli("show", record_id, code=2)

    def test_unreadable_entries_are_reported(self):
        good = self.add("Good record")
        open_dir, closed_dir = self.store / "open", self.store / "closed"
        dangling_id = "O-20260101T000000Z-00000000000a"
        dangling = open_dir / f"{dangling_id}-dangling.md"
        dangling.symlink_to(self.tmp / "missing.md")
        directory = open_dir / "O-20260101T000000Z-00000000000b-directory.md"
        directory.mkdir()
        closed_dangling = closed_dir / "O-20260101T000000Z-00000000000c-gone.md"
        closed_dangling.symlink_to(self.tmp / "gone.md")
        unreadable = None
        if os.geteuid() != 0:
            unreadable = open_dir / "O-20260101T000000Z-00000000000d-unreadable.md"
            unreadable.write_bytes(self.path(good).read_bytes())
            unreadable.chmod(0)
            self.addCleanup(unreadable.chmod, 0o600)
        proc = self.cli("list", "--all")
        self.assertEqual(proc.stdout.split()[0], good)
        for path in filter(None, (dangling, directory, unreadable)):
            self.assertIn(f"cannot read {path}:", proc.stderr)
        self.assertIn(f"cannot read {closed_dangling}:", self.cli("list", "--closed").stderr)
        self.assertIn(str(dangling), self.cli("show", dangling_id, code=2).stderr.splitlines()[-1])



class ConcurrencyTest(CliTest):
    def spawn(self, command):
        return subprocess.Popen(
            [sys.executable, str(SCRIPT), *command],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def collect(self, commands, procs):
        results = [(command, *proc.communicate(timeout=300), proc.returncode) for command, proc in zip(commands, procs)]
        for _, _, err, _ in results:
            self.assertNotIn("Traceback", err)
        return results

    def finish(self, commands, procs):
        results = self.collect(commands, procs)
        for command, _, err, code in results:
            self.assertEqual((code, err), (0, ""), command)
        return results

    def test_parallel_add_recur_and_close(self):
        recur_ids = [self.add(f"Recur target {i}") for i in range(2)]
        close_ids = [self.add(f"Close target {i}") for i in range(4)]
        commands = [
            ["add", "--title", f"Parallel {i}", "--observation", "o", "--cost", "c", "--evidence", "e"]
            for i in range(12)
        ]
        commands += [["recur", rid, "--note", f"run {n}"] for rid in recur_ids for n in range(8)]
        commands += [["close", rid, "--outcome", "dismissed", "--note", "Closed in parallel."] for rid in close_ids]
        random.Random(0).shuffle(commands)
        self.assertGreaterEqual(len(commands), 24)
        results = self.finish(commands, [self.spawn(command) for command in commands])
        added = [out.strip() for command, out, _, _ in results if command[0] == "add"]

        files = sorted(self.store.glob("*/*.md"))
        file_ids = [ID_RE.match(path.name).group(0) for path in files]
        self.assertEqual(len(file_ids), 18)
        self.assertEqual(sorted(file_ids), sorted(set(recur_ids + close_ids + added)))
        titles = sorted(self.record(rid)[0]["title"] for rid in added)
        self.assertEqual(titles, sorted(f"Parallel {i}" for i in range(12)))
        for rid in recur_ids:
            meta, body = self.record(rid)
            self.assertEqual(self.path(rid).parent, self.store / "open")
            self.assertEqual(len(meta["seen"]), 9)
            notes = sorted(re.findall(r"^- \S+: (run \d)$", body, re.M))
            self.assertEqual(notes, [f"run {n}" for n in range(8)])
        for rid in close_ids:
            meta, _ = self.record(rid)
            self.assertEqual(self.path(rid).parent, self.store / "closed")
            self.assertEqual(meta["outcome"], "dismissed")
        self.assertEqual(list(self.store.glob("*/.*.tmp")), [])

    def test_close_racing_recur_on_one_record(self):
        record_id = self.add("Raced")
        commands = [["recur", record_id, "--note", f"run {n}"] for n in range(12)]
        commands.insert(6, ["close", record_id, "--outcome", "fixed", "--note", "Closed during recurrences."])
        results = self.collect(commands, [self.spawn(command) for command in commands])
        succeeded = []
        for command, _, err, code in results:
            if command[0] == "close":
                self.assertEqual((code, err), (0, ""))
            elif code == 0:
                succeeded.append(command[3])
            else:
                self.assertEqual(code, 2, err)
                self.assertIn(f"record {record_id} is closed", err)
        self.assertEqual(self.path(record_id).parent, self.store / "closed")
        meta, body = self.record(record_id)
        self.assertEqual(len(meta["seen"]), 1 + len(succeeded))
        self.assertEqual(sorted(re.findall(r"^- \S+: (run \d+)$", body, re.M)), sorted(succeeded))
        self.cli("recur", record_id, code=2)

    def test_commands_wait_for_the_store_lock(self):
        recurred = self.add("Locked")
        closing = self.add("Closed while locked")
        before = self.snapshot()
        commands = [
            ["add", "--title", "While locked", "--observation", "o", "--cost", "c", "--evidence", "e"],
            ["recur", recurred],
            ["list", "--all"],
            ["show", recurred],
            ["close", closing, "--outcome", "fixed", "--note", "Done."],
        ]
        with open(self.store / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            procs = [self.spawn(command) for command in commands]
            time.sleep(1.5)
            self.assertEqual([proc.poll() for proc in procs], [None] * len(procs))
            self.assertEqual(self.snapshot(), before)
            fcntl.flock(lock, fcntl.LOCK_UN)
        self.finish(commands, procs)
        self.assertEqual(len(self.record(recurred)[0]["seen"]), 2)
        self.assertEqual(self.path(closing).parent, self.store / "closed")
        self.assertEqual(len(list(self.store.glob("open/*.md"))), 2)


if __name__ == "__main__":
    unittest.main()
