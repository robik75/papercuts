#!/usr/bin/env python3
"""Record recurring workflow friction ("papercuts") in a per-user store."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import sys
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEVERITIES = ("low", "medium", "high")
CLOSE_OUTCOMES = ("fixed", "dismissed", "instruction")
OUTCOMES = CLOSE_OUTCOMES + ("expired",)
DEFAULT_STORE = "~/.agents/papercuts"
DEFAULT_EXPIRE_DAYS = 30
TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"
ID_PATTERN = r"O-\d{8}T\d{6}Z-[0-9a-f]{12}"
ID_RE = re.compile(ID_PATTERN)
FILE_RE = re.compile(rf"({ID_PATTERN})-.+\.md")
OPEN_FIELDS = ("id", "title", "severity", "status", "created_at", "seen")
CLOSED_FIELDS = OPEN_FIELDS + ("closed_at", "outcome", "note", "target")
# Fields that a close copies unchanged from the open record.
CARRIED_FIELDS = ("id", "title", "severity", "created_at", "seen")


class PapercutError(Exception):
    """Bad input or store state, reported as one line with exit code 2."""


def one_line(text: object) -> str:
    return " ".join(str(text).split())


def reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, PapercutError) else f"{type(exc).__name__}: {exc}"


def warn(message: str) -> None:
    print(f"papercuts: warning: {one_line(message)}", file=sys.stderr)


def format_time(moment: datetime) -> str:
    return moment.strftime(TIMESTAMP)


def parse_time(value: object, field: str) -> datetime:
    if isinstance(value, str):
        try:
            moment = datetime.strptime(value, TIMESTAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            moment = None
        if moment is not None and format_time(moment) == value:
            return moment
    raise PapercutError(f"{field} is not a valid UTC timestamp of the form YYYY-MM-DDTHH:MM:SSZ")


def new_id(now: datetime) -> str:
    return f"O-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"


def slugify(title: str) -> str:
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48].rstrip("-") or "papercut"


def render(meta: dict, body: str) -> str:
    # A JSON object is also valid YAML, so Markdown tools read the header as usual.
    return f"---\n{json.dumps(meta, indent=2, ensure_ascii=False)}\n---\n{body}"


def render_body(observation: str, cost: str, evidence: str, remedy: str | None) -> str:
    sections = [("Observation", observation), ("Cost", cost), ("Evidence", evidence)]
    if remedy is not None:
        sections.append(("Likely remedy", remedy))
    # Occurrences stays last: recur appends its notes at the end of the file.
    return "".join(f"\n## {heading}\n\n{content}\n" for heading, content in sections) + "\n## Occurrences\n\n"


def _unique_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise PapercutError(f"duplicate key {key!r} in the header")
        result[key] = value
    return result


def check_meta(meta: object, file_id: str, status: str) -> dict:
    if not isinstance(meta, dict):
        raise PapercutError("the header is not a JSON object")
    if meta.get("status") != status:
        raise PapercutError(f"status must be {status!r} for a file in {status}/")
    fields = CLOSED_FIELDS if status == "closed" else OPEN_FIELDS
    unexpected = [key for key in meta if key not in fields]
    missing = [key for key in fields if key != "target" and key not in meta]
    if unexpected or missing:
        raise PapercutError(f"unexpected fields {unexpected}" if unexpected else f"missing fields {missing}")
    if meta["id"] != file_id:
        raise PapercutError("id does not match the file name")
    if not isinstance(meta["title"], str) or not meta["title"].strip():
        raise PapercutError("title must be a non-empty string")
    if meta["severity"] not in SEVERITIES:
        raise PapercutError("severity must be one of " + ", ".join(SEVERITIES))
    created = parse_time(meta["created_at"], "created_at")
    if not isinstance(meta["seen"], list) or not meta["seen"]:
        raise PapercutError("seen must be a non-empty list of timestamps")
    sightings = [parse_time(value, "each seen entry") for value in meta["seen"]]
    if sightings[0] != created or sightings != sorted(sightings):
        raise PapercutError("seen must start with created_at and be in chronological order")
    if status == "closed":
        parse_time(meta["closed_at"], "closed_at")
        if meta["outcome"] not in OUTCOMES:
            raise PapercutError("outcome must be one of " + ", ".join(OUTCOMES))
        if not isinstance(meta["note"], str):
            raise PapercutError("note must be a string")
        target = meta.get("target")
        if (meta["outcome"] == "instruction") != (isinstance(target, str) and bool(target.strip())):
            raise PapercutError("target must name the instruction file, and only for outcome 'instruction'")
    return meta


class Record:
    def __init__(self, path: Path, status: str):
        match = FILE_RE.fullmatch(path.name)
        if not match:
            raise PapercutError("the file name is not <id>-<slug>.md")
        with open(path, encoding="utf-8", newline="") as handle:
            self.raw = handle.read()
        end = self.raw.find("\n---\n", 3) if self.raw.startswith("---\n") else -1
        if end == -1:
            raise PapercutError("the file does not start with a header between --- lines")
        meta = json.loads(self.raw[4:end], object_pairs_hook=_unique_keys)
        self.meta = check_meta(meta, match.group(1), status)
        self.body = self.raw[end + 5 :]
        self.path = path

    @property
    def id(self) -> str:
        return self.meta["id"]

    @property
    def is_open(self) -> bool:
        return self.meta["status"] == "open"

    @property
    def seen_count(self) -> int:
        return len(self.meta["seen"])

    @property
    def is_due(self) -> bool:
        return self.seen_count >= 2 or self.meta["severity"] == "high"

    def last_seen(self) -> datetime:
        return parse_time(self.meta["seen"][-1], "seen")

    def summary(self) -> str:
        severity = self.meta["severity"]
        return f"{self.id}  {self.seen_count}x  {severity:<6}  {one_line(self.meta['title'])}"


def _write_temp(directory: Path, text: str) -> str:
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def replace_file(path: Path, text: str) -> None:
    tmp = _write_temp(path.parent, text)
    try:
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def create_file(path: Path, text: str) -> None:
    """Create path atomically; a hard link never replaces an existing file."""
    tmp = _write_temp(path.parent, text)
    try:
        os.link(tmp, path)
    except FileExistsError:
        raise PapercutError(f"refusing to overwrite {path}") from None
    finally:
        os.unlink(tmp)


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.dirs = {"open": root / "open", "closed": root / "closed"}

    @classmethod
    def from_env(cls) -> Store:
        raw = os.environ.get("PAPERCUTS_HOME") or DEFAULT_STORE
        return cls(Path(os.path.abspath(os.path.expanduser(raw))))

    @contextlib.contextmanager
    def locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for directory in self.dirs.values():
            directory.mkdir(exist_ok=True)
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def files(self, status: str) -> list[Path]:
        return sorted(path for path in self.dirs[status].iterdir() if path.name.endswith(".md"))

    def read(self, path: Path, status: str) -> Record:
        try:
            return Record(path, status)
        except Exception as exc:  # One bad file must not stop commands on the others.
            raise PapercutError(f"cannot read {path}: {reason(exc)}") from None

    def load_all(self, status: str) -> list[Record]:
        records = []
        for path in self.files(status):
            try:
                records.append(self.read(path, status))
            except PapercutError as exc:
                warn(str(exc))
        return records

    def entries_by_id(self) -> dict[str, list[tuple[Path, str]]]:
        entries: dict[str, list[tuple[Path, str]]] = {}
        for status in self.dirs:
            for path in self.files(status):
                match = FILE_RE.fullmatch(path.name)
                if match:
                    entries.setdefault(match.group(1), []).append((path, status))
        return entries

    def load(self, record_id: str) -> Record:
        hits = self.entries_by_id().get(record_id, [])
        if not hits:
            raise PapercutError(f"no record {record_id}")
        if len(hits) > 1:
            paths = ", ".join(str(path) for path, _ in hits)
            raise PapercutError(f"record {record_id} has more than one file: {paths}")
        return self.read(*hits[0])

    def close(self, record: Record, outcome: str, note: str, now: datetime, target: str | None = None) -> None:
        # Publish the closed copy before removing the open one. A crash in
        # between leaves two copies that recover() resolves on the next run.
        meta = dict(record.meta)
        meta.update(status="closed", closed_at=format_time(now), outcome=outcome, note=note)
        if target is not None:
            meta["target"] = target
        create_file(self.dirs["closed"] / record.path.name, render(meta, record.body))
        os.unlink(record.path)

    def recover(self) -> set[str]:
        """Finish interrupted closes; warn about and return ids that still have several files."""
        conflicts = set()
        for record_id, entries in self.entries_by_id().items():
            if len(entries) < 2:
                continue
            detail = ""
            try:
                if [status for _, status in entries] == ["open", "closed"]:
                    opened, closed = Record(*entries[0]), Record(*entries[1])
                    if opened.body == closed.body and all(
                        opened.meta[key] == closed.meta[key] for key in CARRIED_FIELDS
                    ):
                        os.unlink(opened.path)
                        continue
            except Exception as exc:  # Reported with the conflict below; other records go on.
                detail = f" ({reason(exc)})"
            conflicts.add(record_id)
            paths = ", ".join(str(path) for path, _ in entries)
            warn(f"record {record_id} has more than one file: {paths}{detail}")
        return conflicts


def expire_days_setting() -> int:
    raw = os.environ.get("PAPERCUTS_EXPIRE_DAYS", "")
    if not raw:
        return DEFAULT_EXPIRE_DAYS
    if not re.fullmatch(r"[0-9]{1,9}", raw):
        raise PapercutError("PAPERCUTS_EXPIRE_DAYS must be a non-negative whole number of days")
    return int(raw)


def sweep(store: Store, expire_days: int, now: datetime, conflicts: set[str]) -> list[Record]:
    """Close open records seen once, not high, whose only sighting is at least expire_days old.

    Returns the records that stay open.
    """
    window = timedelta(days=expire_days)
    kept = []
    for record in store.load_all("open"):
        if record.id not in conflicts and not record.is_due and now - record.last_seen() >= window:
            note = f"Seen once; not seen again within {expire_days} days."
            try:
                store.close(record, "expired", note, now)
                continue
            except Exception as exc:  # The record stays open; the command goes on.
                warn(f"cannot expire {record.path}: {reason(exc)}")
        kept.append(record)
    return kept


def cmd_add(store: Store, open_records: list[Record], args: argparse.Namespace, now: datetime) -> None:
    record_id = new_id(now)
    if store.entries_by_id().get(record_id):
        raise PapercutError(f"record {record_id} already exists")
    stamp = format_time(now)
    meta = {
        "id": record_id,
        "title": args.title,
        "severity": args.severity,
        "status": "open",
        "created_at": stamp,
        "seen": [stamp],
    }
    body = render_body(args.observation, args.cost, args.evidence, args.remedy)
    create_file(store.dirs["open"] / f"{record_id}-{slugify(args.title)}.md", render(meta, body))
    print(record_id)


def cmd_recur(store: Store, open_records: list[Record], args: argparse.Namespace, now: datetime) -> None:
    record = store.load(args.id)
    if not record.is_open:
        raise PapercutError(f"record {args.id} is closed; add a new record instead")
    # If the clock went back, repeat the last sighting time so seen stays in order.
    stamp = format_time(max(now, record.last_seen()))
    record.meta["seen"].append(stamp)
    body = record.body
    if args.note is not None:
        body += ("" if body.endswith("\n") else "\n") + f"- {stamp}: {args.note}\n"
    replace_file(record.path, render(record.meta, body))
    print(record.summary())


def cmd_list(store: Store, open_records: list[Record], args: argparse.Namespace, now: datetime) -> None:
    if args.closed:
        records = store.load_all("closed")
    elif args.all:
        records = open_records
    else:
        records = [record for record in open_records if record.is_due]
    if args.match is not None:
        needle = args.match.casefold()
        records = [r for r in records if needle in r.meta["title"].casefold() or needle in r.body.casefold()]
    records.sort(key=lambda r: (-SEVERITIES.index(r.meta["severity"]), -r.seen_count, r.id))
    for record in records:
        print(record.summary())


def cmd_show(store: Store, open_records: list[Record], args: argparse.Namespace, now: datetime) -> None:
    sys.stdout.write(store.load(args.id).raw)


def cmd_close(store: Store, open_records: list[Record], args: argparse.Namespace, now: datetime) -> None:
    record = store.load(args.id)
    if not record.is_open:
        raise PapercutError(f"record {args.id} is already closed")
    store.close(record, args.outcome, args.note, now, args.target)
    print(f"{args.id} closed: {args.outcome}")


def _require_text(value: str, flag: str) -> str:
    """Return value unchanged; reject it if it is blank."""
    if not value.strip():
        raise PapercutError(f"{flag} must not be empty")
    return value


def check_args(args: argparse.Namespace) -> None:
    """Validate arguments before the store is touched."""
    if args.command == "add":
        args.title = _require_text(one_line(args.title), "--title")
        for flag in ("observation", "cost", "evidence", "remedy"):
            if getattr(args, flag) is not None:
                _require_text(getattr(args, flag), f"--{flag}")
        return
    if args.command == "list":
        return
    args.id = args.id.strip()
    if not ID_RE.fullmatch(args.id):
        raise PapercutError(f"invalid record id {args.id!r}")
    if args.command == "recur" and args.note is not None:
        args.note = _require_text(one_line(args.note), "--note")
    if args.command == "close":
        _require_text(args.note, "--note")
        if args.outcome == "instruction":
            if args.target is None:
                raise PapercutError("--target is required with --outcome instruction")
            args.target = os.path.abspath(os.path.expanduser(_require_text(args.target, "--target").strip()))
        elif args.target is not None:
            raise PapercutError("--target is only allowed with --outcome instruction")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.exit(2, f"papercuts: error: {one_line(message)}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="papercuts",
        description=(
            "Record papercuts: concrete, avoidable workflow friction that is likely to recur. "
            "Records are Markdown files with a JSON header, in open/ and closed/ under "
            "$PAPERCUTS_HOME (default ~/.agents/papercuts). A record is due when it has been "
            "seen at least twice or its severity is high. Every command first finishes any "
            "interrupted close, then closes, with outcome expired, each open record seen once "
            "and not high whose only sighting is at least $PAPERCUTS_EXPIRE_DAYS (default 30) "
            "days old."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    add = commands.add_parser("add", help="record a new papercut and print its id")
    add.add_argument("--title", required=True, help="one-line summary")
    add.add_argument("--observation", required=True, help="what happened")
    add.add_argument("--cost", required=True, help="what it cost: time, reruns, context, a blocked handoff")
    add.add_argument("--evidence", required=True, help="the command, error message or path")
    add.add_argument("--remedy", help="the likely remedy, if known")
    add.add_argument(
        "--severity", choices=SEVERITIES, default="medium", help="default: medium; high is due at once"
    )
    add.set_defaults(handler=cmd_add)

    recur = commands.add_parser("recur", help="record another sighting of an open papercut")
    recur.add_argument("id")
    recur.add_argument("--note", help="one line about this sighting, appended at the end, under Occurrences")
    recur.set_defaults(handler=cmd_recur)

    listing = commands.add_parser("list", help="list due open papercuts: seen at least twice, or high")
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true", help="list every open papercut")
    scope.add_argument("--closed", action="store_true", help="list closed papercuts")
    listing.add_argument(
        "--match", metavar="TEXT", help="only records whose title or body contains TEXT, ignoring case"
    )
    listing.set_defaults(handler=cmd_list)

    show = commands.add_parser("show", help="print a papercut record")
    show.add_argument("id")
    show.set_defaults(handler=cmd_show)

    close = commands.add_parser("close", help="close an open papercut and move it to closed/")
    close.add_argument("id")
    close.add_argument("--outcome", required=True, choices=CLOSE_OUTCOMES)
    close.add_argument(
        "--note", required=True, help="why it was closed; for instruction, the text added to the instruction file"
    )
    close.add_argument(
        "--target",
        metavar="FILE",
        help="the instruction file the rule was added to; required for, and only allowed with, --outcome instruction",
    )
    close.set_defaults(handler=cmd_close)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_args(args)
        store = Store.from_env()
        expire_days = expire_days_setting()
        with store.locked():
            now = datetime.now(timezone.utc)
            conflicts = store.recover()
            open_records = sweep(store, expire_days, now, conflicts)
            args.handler(store, open_records, args, now)
    except PapercutError as exc:
        print(f"papercuts: error: {one_line(exc)}", file=sys.stderr)
        return 2
    except Exception as exc:  # Anything else is reported as one line, not a traceback.
        print(f"papercuts: error: {one_line(reason(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
