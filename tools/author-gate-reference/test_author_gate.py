"""作者启动门禁参考判定的离线测试：只用虚构向量与合成快照，不调用模型、不联网、不读写真实状态。"""

import ast
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import author_gate as gate


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
VECTORS = ROOT / "examples/author-gate/vectors.json"
CONTRACT = ROOT / "routing/AUTHOR-GATE.md"
README = HERE / "README.md"
CODE = re.compile(r"(?:AUTHOR|PROBE)-[A-Z0-9]+(?:-[A-Z0-9]+)*")
# Codes only a real wrapper can raise: the reference never runs inside a sandbox.
EXECUTOR_ONLY = {"AUTHOR-PERMIT-MISSING"}
EXCEPTION_SEQUENCE = "managed-exception-single-use"
# The usable id syntax as the README states it, restated here rather than borrowed from the reference.
USABLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
# A persisted void carries every documented field (contract section 8); only sequence steps may use the shorthand.
VOID_FIELDS = ("type", "permit_id", "run_id", "work_id", "reason", "entry", "voided_at")
VOIDED_AT = "2026-01-02T00:00:00+00:00"
# The fields a sequence's {"void": ...} step may state instead of the runner's defaults (README, vector format).
VOID_OVERRIDES = ("run_id", "reason", "entry", "voided_at")
# An issued permit carries exactly the fields of contract section 8, restated here: no further record is evidence.
PERMIT_FIELDS = ("type", "permit_id", "run_id", "work_id", "linked_ids_sha256", "authors_before", "lock_before",
                 "family", "role", "risk", "auth_resolved", "model", "policy", "exception_id", "entry", "issued_at")
# The fields every permit line has, one issued before the others were required included (contract section 8).
PERMIT_LINE_FIELDS = ("type", "permit_id", "work_id", "family", "role", "exception_id")
# The vectors' policy families as a delivery caller holding that policy passes them (keyword families).
FAMILIES = ["engine-alpha", "engine-beta", "engine-gamma"]
# Fixture entries whose snapshots persist an incomplete void on purpose, to show it is a damaged line.
INCOMPLETE_VOID_ENTRIES = {"void-incomplete-record-not-a-void", "void-incomplete-outside-set-skipped",
                           "void-incomplete-on-its-own-task", "void-shorthand-versus-persisted"}


def strict_json(text):
    """Parse a fixture strictly (no duplicate keys, no NaN) without borrowing the parser under test."""
    def pairs(items):
        if len({key for key, _ in items}) != len(items):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(name):
        raise ValueError(name)

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def vectors():
    return strict_json(VECTORS.read_text(encoding="utf-8"))


def sequence(sequence_id):
    """A sequence picked by id, so adding or reordering sequences never changes what a test reads."""
    matches = [item for item in vectors()["sequences"] if item["id"] == sequence_id]
    if len(matches) != 1:
        raise LookupError(sequence_id)
    return matches[0]


def approval(approval_id):
    approvals = sequence(EXCEPTION_SEQUENCE)["snapshot"]["exceptions"]["approvals"]
    matches = [item for item in approvals if item["approval_id"] == approval_id]
    if len(matches) != 1:
        raise LookupError(approval_id)
    return matches[0]


def launch_labels(document):
    """Every launch the runner must report, in document order: vectors by id, sequence steps as id#step."""
    labels = [vector["id"] for vector in document["vectors"]]
    for item in document["sequences"]:
        labels += ["%s#%d" % (item["id"], number) for number, step in enumerate(item["steps"], 1) if "request" in step]
    return labels


def default_permit_id(label):
    """The permit id a fixture step that states none is issued under (README, vector format): p-LABEL while that is a
    usable id, otherwise p- and the SHA-256 of LABEL's UTF-8 bytes."""
    if USABLE_ID.fullmatch("p-" + label):
        return "p-" + label
    return "p-" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def void_line(permit_id, work_id="W-A", run_id="run-void", **fields):
    """A void as the host persists it, with every documented field (contract section 8); FIELDS change or add some."""
    return {"type": "void", "permit_id": permit_id, "run_id": run_id, "work_id": work_id, "reason": "never_started",
            "entry": "host", "voided_at": VOIDED_AT, **fields}


def complete_void(line):
    """Whether LINE has the documented void shape: exactly the void fields, each a non-empty single-line string."""
    return (isinstance(line, dict) and set(line) == set(VOID_FIELDS) and line["type"] == "void"
            and line["reason"] == "never_started"
            and all(isinstance(line[key], str) and line[key].strip() and "\n" not in line[key] for key in VOID_FIELDS)
            and all(USABLE_ID.fullmatch(line[key]) for key in ("permit_id", "run_id", "work_id")))


def usable(value):
    return isinstance(value, str) and USABLE_ID.fullmatch(value) is not None


def well_formed_permit(line):
    """Whether LINE reads as a permit line (contract section 8, older lines): type permit, at least PERMIT_LINE_FIELDS
    and nothing outside PERMIT_FIELDS, usable ids, role code, other or review, and no exception or a usable one. Any
    usable family name will do, as the sequence's void shorthand reads it (README, vector format)."""
    return (isinstance(line, dict) and line.get("type") == "permit"
            and set(PERMIT_LINE_FIELDS) <= set(line) <= set(PERMIT_FIELDS)
            and all(usable(line[key]) for key in ("permit_id", "work_id", "family"))
            and line["role"] in ("code", "other", "review")
            and (line["exception_id"] is None or usable(line["exception_id"])))


def expand_void(void, permits):
    """The complete record a sequence's {"void": ...} shorthand stands for (README, vector format): the run id of the
    first well-formed permit line with that id while it is usable, else none (no such line, or one naming no usable
    run; never invented, never taken from a damaged line), entry host and the fixed time. The fields the step states
    win."""
    lines = [line for line in permits if well_formed_permit(line) and line["permit_id"] == void.get("permit_id")]
    run_id = lines[0].get("run_id") if lines else None
    return {**void_line(void["permit_id"], void["work_id"], run_id if usable(run_id) else None), **void}


def replay(document):
    """[(label, step, result, out)] for every launch, replayed here instead of by gate.run_document."""
    launches = []

    def launch(label, step, snapshot, pol):
        stage = step.get("stage", "early")
        if stage != "permit":
            launches.append((label, step, gate.evaluate(step["request"], snapshot, pol, stage), None))
            return None
        out = gate.issue_permit(step["request"], snapshot, pol, step.get("permit_id", default_permit_id(label)))
        launches.append((label, step, out["result"], out))
        return out["permit"]

    for vector in document["vectors"]:
        launch(vector["id"], vector, vector["snapshot"], {**document["policy"], **vector.get("policy", {})})
    for item in document["sequences"]:
        pol = {**document["policy"], **item.get("policy", {})}
        snapshot = copy.deepcopy(item["snapshot"])
        permits, runs = snapshot.setdefault("permits", []), snapshot.setdefault("runs", [])
        for number, step in enumerate(item["steps"], 1):
            if "run" in step:
                runs.append(copy.deepcopy(step["run"]))
            elif "void" in step:
                permits.append(expand_void(step["void"], permits))
            else:
                permit = launch("%s#%d" % (item["id"], number), step, snapshot, pol)
                if permit is not None:
                    permits.append(permit)
    return launches


def canonical_sha256(record):
    text = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def linked_digest(ids):
    """linked_ids_sha256 as contract section 8 states it: the SHA-256 of the ids, sorted, as a JSON array."""
    return hashlib.sha256(json.dumps(sorted(ids)).encode("utf-8")).hexdigest()


# A ledger line is JSON text: an escaped lone surrogate parses into a string no UTF-8 encoder accepts.
LONE_SURROGATES = (json.loads('"\\ud800"'), json.loads('"\\udfff"'))
# What a lenient JSON reader makes of NaN, Infinity and -Infinity: numbers strict JSON has no form for.
NON_FINITE = tuple(json.loads(token) for token in ("NaN", "Infinity", "-Infinity"))


def lenient_digests(record):
    """{how: digest}: digests a writer could have taken over RECORD by encoding what UTF-8 cannot; none is canonical."""
    text = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    escaped = json.dumps(record, sort_keys=True, separators=(",", ":"))
    digests = {errors: hashlib.sha256(text.encode("utf-8", errors)).hexdigest()
               for errors in ("surrogatepass", "replace", "backslashreplace")}
    return {**digests, "ascii-escaped": hashlib.sha256(escaped.encode("ascii")).hexdigest()}


def strict_form(value):
    """VALUE's canonical JSON held to strict JSON and UTF-8 (contract section 8) as bytes, or None when it has none."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8")
    except (TypeError, ValueError):
        return None


def run_child(*args):
    """Run a child Python offline; it writes UTF-8 (-X utf8 survives -I) and the parent decodes UTF-8 strictly."""
    env = {key: value for key, value in os.environ.items() if key != "ORCHESTRA_PRIVATE_WORDS"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run([sys.executable, "-X", "utf8", *args], env=env, capture_output=True, encoding="utf-8")


def policy(**changes):
    return {**vectors()["policy"], **changes}


def request(**fields):
    """A launch as the executor states it; a run id is assigned by the time a permit is issued."""
    return {"engine": "engine-alpha", "role": "code", "work_id": "W-A", "ack": "W-A:engine-alpha:code",
            "run_id": "run-1", **fields}


def beta_wrote(high=True):
    registry = {"high_risk": ["W-A"]} if high else {}
    return {"registry": registry, "runs": [{"work_id": "W-A", "engine": "engine-beta", "role": "code"}]}


def both_wrote(high=True, **registry):
    """W-A already written by both pair families; keyword fields go into the managed registry."""
    registry = {"high_risk": ["W-A"], **registry} if high else registry
    return {"registry": registry, "runs": [{"work_id": "W-A", "engine": "engine-beta", "role": "code"},
                                           {"work_id": "W-A", "engine": "engine-alpha", "role": "code"}]}


def writer(engine, work_id="W-A", **fields):
    return request(engine=engine, work_id=work_id, ack=f"{work_id}:{engine}:code", **fields)


def reviewer(engine, risk="normal", **fields):
    return {"engine": engine, "role": "review", "work_id": "W-A", "risk": risk, "run_id": "run-review", **fields}


NO_RUN_ID = ({}, {"run_id": None}, {"run_id": ""})


def without_run_id(record, **fields):
    """RECORD (a request, permit or run row) with its run id left out, then FIELDS (e.g. one of NO_RUN_ID)."""
    return {**{key: value for key, value in record.items() if key != "run_id"}, **fields}


def without(record, *names):
    return {key: value for key, value in record.items() if key not in names}


def permit_line(permit_id, work_id="W-A", family="engine-beta", role="code", **fields):
    """A permit line as an executor appends it; only the fields the gate reads, then FIELDS (a run id, a time)."""
    return {"type": "permit", "permit_id": permit_id, "work_id": work_id, "family": family, "role": role,
            "exception_id": None, **fields}


def admitted_launches():
    """(label, request, snapshot): a writer, a review and an exception launch, each admitted with a run id."""
    consume = {"exception_id": "EXC-W-A-1", "now": "2026-01-02T00:00:00+00:00",
               "input_sha256": approval("EXC-W-A-1")["input_sha256"]}
    return [("writer", writer("engine-alpha"), {}), ("review", reviewer("engine-alpha"), beta_wrote(high=False)),
            ("exception", writer("engine-alpha", **consume), sequence(EXCEPTION_SEQUENCE)["snapshot"])]


def run_row(out):
    """The run record an executor writes after launching under an issued permit."""
    permit = out["permit"]
    return {"run_id": permit["run_id"], "work_id": permit["work_id"], "engine": permit["family"],
            "role": permit["role"], "author_launch_policy": "author-launch/v2",
            "launch_permit_id": permit["permit_id"], "launch_permit_sha256": out["permit_sha256"],
            "actual_engine_families": [permit["family"]]}


# Instants are frozen here as datetime values, never read back through datetime.fromisoformat.
UTC = dt.timezone.utc
T0 = dt.datetime(2026, 1, 2, tzinfo=UTC)  # 2026-01-02T00:00:00Z, the fixtures' default time
MICRO = dt.timedelta(microseconds=1)


def t0(microseconds=0):
    return T0 + dt.timedelta(microseconds=microseconds)


def utc_text(instant):
    """INSTANT as every supported Python has always read it: extended, six fraction digits and +00:00."""
    return instant.isoformat(timespec="microseconds")


# The format Python 3.10 documents for fromisoformat, which every later Python reads alike:
# YYYY-MM-DD[*HH[:MM[:SS[.fff[fff]]]][+HH:MM[:SS[.ffffff]]]]. Python 3.11 and later read far more.
PY310_TIME = r"\d{2}(?::\d{2}(?::\d{2}(?:\.\d{3}(?:\d{3})?)?)?)?(?:[+-]\d{2}:\d{2}(?::\d{2}(?:\.\d{6})?)?)?"
PY310 = {"date": r"\d{4}-\d{2}-\d{2}", "time": PY310_TIME, "datetime": r"\d{4}-\d{2}-\d{2}(?:." + PY310_TIME + ")?"}


def py310_bindings():
    """Stand-ins for every name the gate binds to datetime or to its date, datetime and time classes: the same, but
    their fromisoformat refuses anything outside that documented format. Normalizing first and then parsing is
    unaffected; a spelling left to the running interpreter is decided differently under them on 3.11 and later."""
    def narrowed(base, grammar):
        class Narrowed(base):
            @classmethod
            def fromisoformat(cls, text):
                if isinstance(text, str) and re.fullmatch(grammar, text, re.ASCII | re.DOTALL) is None:
                    raise ValueError("Python 3.10 does not read this")
                return super().fromisoformat(text)
        return Narrowed

    classes = {name: narrowed(getattr(dt, name), grammar) for name, grammar in PY310.items()}
    module = types.ModuleType(dt.__name__)
    module.__dict__.update(vars(dt), **classes)
    swaps = [(dt, module)] + [(getattr(dt, name), cls) for name, cls in classes.items()]
    return {name: new for name, value in vars(gate).items() for old, new in swaps if value is old}


class VectorTests(unittest.TestCase):
    def test_every_entry_has_the_documented_shape(self):
        document = vectors()
        self.assertEqual(document["format"], "author-gate-vectors/1")
        for vector in document["vectors"]:
            with self.subTest(vector=vector["id"]):
                self.assertLessEqual({"id", "covers", "note", "snapshot", "request", "expect"}, set(vector))
                self.assertLessEqual(set(vector), {"id", "covers", "note", "policy", "snapshot", "stage", "permit_id",
                                                   "request", "expect"})
                self.assertIn(vector.get("stage", "early"), ("early", "permit"))
                self.assertTrue(vector["covers"] and vector["expect"])
        for item in document["sequences"]:
            with self.subTest(sequence=item["id"]):
                self.assertLessEqual({"id", "covers", "note", "snapshot", "steps"}, set(item))
                self.assertLessEqual(set(item), {"id", "covers", "note", "policy", "snapshot", "steps"})
                self.assertTrue(item["covers"] and item["steps"])
                for step in item["steps"]:
                    if "request" in step:
                        self.assertLessEqual(set(step), {"stage", "permit_id", "request", "expect"})
                        self.assertIn(step.get("stage", "early"), ("early", "permit"))
                        self.assertTrue(step["expect"])
                    else:
                        self.assertIn(set(step), ({"run"}, {"void"}))
                        if "void" in step:
                            # The documented shorthand, optionally stating fields the runner would otherwise fill in;
                            # the runner writes the complete record.
                            self.assertLessEqual({"permit_id", "work_id"}, set(step["void"]))
                            self.assertLessEqual(set(step["void"]), {"permit_id", "work_id", *VOID_OVERRIDES})

    def test_persisted_voids_carry_the_documented_fields(self):
        # Snapshots are ledgers as persisted, so their voids are complete records; the few entries that persist an
        # incomplete one do so to show it is a damaged line, not a void.
        document = vectors()
        incomplete = set()
        for item in document["vectors"] + document["sequences"]:
            for line in item["snapshot"].get("permits", []):
                if isinstance(line, dict) and line.get("type") == "void" and not complete_void(line):
                    incomplete.add(item["id"])
        self.assertEqual(incomplete, INCOMPLETE_VOID_ENTRIES)
        self.assertTrue(complete_void(void_line("p-1")))
        for field in VOID_FIELDS[1:]:
            with self.subTest(field=field):
                self.assertFalse(complete_void(without(void_line("p-1"), field)))

    def test_the_runner_reports_every_launch_once_in_document_order(self):
        document = vectors()
        labels = launch_labels(document)
        self.assertEqual(len(set(labels)), len(labels))
        outcomes = gate.run_document(document)
        self.assertEqual([label for label, _, _ in outcomes], labels)
        self.assertEqual([(label, list(mismatches)) for label, ok, mismatches in outcomes if not ok or mismatches], [])

    def test_every_expectation_holds_when_replayed_independently(self):
        self.assertReplayHolds(vectors())

    def assertReplayHolds(self, document):
        """Check every expectation of DOCUMENT on the independent replay; returns the replayed launches."""
        launches = replay(document)
        self.assertEqual([label for label, *_ in launches], launch_labels(document))
        for label, step, result, out in launches:
            expect = step["expect"]
            with self.subTest(launch=label):
                for key, value in expect.items():
                    if key != "permit":
                        self.assertIn(key, result)
                        self.assertEqual(result[key], value, key)
                if out is None:
                    self.assertIsNone(expect.get("permit"))
                    continue
                permit = out["permit"]
                # The permit stage issues a permit exactly when it admits, and audits exactly when it refuses.
                self.assertEqual((permit is not None, out["refusal"] is None), (result["allowed"], result["allowed"]))
                if permit is not None:
                    self.assertEqual(out["permit_sha256"], canonical_sha256(permit))
                if "permit" in expect and expect["permit"] is None:
                    self.assertIsNone(permit)
                elif "permit" in expect:
                    self.assertIsNotNone(permit)
                    self.assertLessEqual(set(expect["permit"]), set(permit))
                    self.assertEqual({key: permit[key] for key in expect["permit"]}, expect["permit"])
        return launches

    def test_vectors_cover_every_contract_topic(self):
        document = vectors()
        covers = {tag for item in document["vectors"] + document["sequences"] for tag in item["covers"]}
        self.assertLessEqual({"writer-lock", "second-family", "dual-existing", "review", "serialization",
                              "probe-identity", "probe-isolation", "probe-purpose", "fail-closed", "exception",
                              "permit", "family", "linked-set", "risk", "ack", "writer-resume", "time"}, covers)

    def test_contract_and_vectors_name_the_same_codes(self):
        documented = set(CODE.findall(CONTRACT.read_text(encoding="utf-8")))
        text = VECTORS.read_text(encoding="utf-8")
        expected = set(CODE.findall(text))
        unit_only = {"AUTHOR-SOURCE-REGISTRY-FORMAT", "AUTHOR-SOURCE-LEDGER-FORMAT"}
        self.assertLessEqual(expected, documented)
        self.assertEqual(documented - expected - unit_only - EXECUTOR_ONLY, set())
        self.assertLessEqual(set(gate.MISSING_APPROVAL), documented)

    def test_vectors_use_fictitious_names_only(self):
        document = vectors()
        self.assertTrue(all(f.startswith("engine-") for f in document["policy"]["families"]))
        requests = [v["request"] for v in document["vectors"]]
        requests += [s["request"] for q in document["sequences"] for s in q["steps"] if "request" in s]
        for item in requests:
            with self.subTest(work_id=item["work_id"]):
                self.assertRegex(item["work_id"], r"^W-[A-Z0-9-]+$")
                self.assertTrue(item["engine"].startswith("engine-"))

    def test_a_wrong_expectation_is_reported_by_key_name(self):
        document = vectors()
        document["vectors"][0]["expect"]["codes"] = ["AUTHOR-LOCK-MISMATCH"]
        label, ok, mismatches = gate.run_document(document)[0]
        self.assertEqual((label, ok, mismatches), (document["vectors"][0]["id"], False, ["codes"]))

    def test_an_omitted_permit_id_is_derived_and_replayed_independently(self):
        # Labels stay the entry id and id#step even at the longest legal id. A step without a permit id is issued
        # p-LABEL while that is a usable id (labels up to 126 characters), else p- and the SHA-256 of the label's
        # UTF-8 bytes; worked out here from the README, then checked on the runner and on the independent replay.
        # The permit is a ledger line the next launch reads as an author, and a default id already taken is refused.
        fits, hashed, longest, sequence_id = "v" + "x" * 125, "v" + "x" * 126, "v" + "x" * 127, "s" + "x" * 127

        def sha(label):
            return "p-" + hashlib.sha256(label.encode("utf-8")).hexdigest()

        derived = {"v-short": "p-v-short", fits: "p-" + fits, hashed: sha(hashed), longest: sha(longest),
                   sequence_id + "#1": sha(sequence_id + "#1"), sequence_id + "#3": sha(sequence_id + "#3")}
        self.assertEqual({label: default_permit_id(label) for label in derived}, derived)

        def issue(label, run_id="run-1"):
            return {"stage": "permit", "request": writer("engine-beta", run_id=run_id),
                    "expect": {"allowed": True, "codes": [],
                               "permit": {"permit_id": derived[label], "run_id": run_id, "family": "engine-beta"}}}

        after = {"request": writer("engine-alpha"),
                 "expect": {"allowed": False, "codes": ["AUTHOR-LOCK-MISMATCH"], "authors_before": ["engine-beta"]}}
        taken = {"id": "v-taken", "snapshot": {"permits": [permit_line("p-v-taken", "W-C")]}, "stage": "permit",
                 "request": writer("engine-alpha"),
                 "expect": {"allowed": False, "codes": ["AUTHOR-PERMIT-WRITE"], "reason": "permit-id", "permit": None}}
        document = {**vectors(),
                    "vectors": [{"id": label, "snapshot": {}, **issue(label)} for label in ("v-short", fits, hashed, longest)]
                    + [taken],
                    "sequences": [{"id": sequence_id, "snapshot": {},
                                   "steps": [issue(sequence_id + "#1"), after, issue(sequence_id + "#3", "run-3")]}]}
        labels = launch_labels(document)
        self.assertEqual(gate.run_document(document), [(label, True, []) for label in labels])
        launches = self.assertReplayHolds(document)
        issued = {label: out["permit"]["permit_id"] for label, _, _, out in launches if out and out["permit"]}
        self.assertEqual(issued, derived)

    def test_only_the_sequence_void_shorthand_is_completed(self):
        # A {"void": ...} step stands for the complete record the host writes, so it cancels the permit it names. A
        # void persisted in a snapshot is read as it is: without run_id, entry and voided_at it is a damaged line on
        # its task, in a vector and in a sequence alike. With no permit line to take a run id from, the shorthand
        # names no run either: neither the runner nor this replay invents one, so it is a damaged line too.
        bare = {"type": "void", "permit_id": "p-b", "work_id": "W-A", "reason": "never_started"}
        issue = {"stage": "permit", "permit_id": "p-b", "request": writer("engine-beta", run_id="run-b"),
                 "expect": {"allowed": True, "codes": []}}
        counted = {"request": writer("engine-alpha"), "expect": {"allowed": False, "codes": ["AUTHOR-LOCK-MISMATCH"]}}
        cancelled = {"request": writer("engine-alpha"),
                     "expect": {"allowed": True, "codes": [], "authors_before": [],
                                "lock_before": {"state": "none", "family": None}}}
        corrupt = {"request": writer("engine-alpha"), "expect": {"allowed": False, "codes": ["AUTHOR-PERMIT-FORMAT"]}}
        document = {**vectors(),
                    "vectors": [{"id": "persisted-bare", "snapshot": {"permits": [permit_line("p-b"), bare]}, **corrupt},
                                {"id": "persisted-complete",
                                 "snapshot": {"permits": [permit_line("p-b", run_id="run-b"),
                                                          void_line("p-b", run_id="run-b")]},
                                 **cancelled}],
                    "sequences": [{"id": "shorthand", "snapshot": {},
                                   "steps": [issue, counted, {"void": {"permit_id": "p-b", "work_id": "W-A"}},
                                             cancelled]},
                                  {"id": "persisted-in-sequence", "snapshot": {"permits": [permit_line("p-b"), bare]},
                                   "steps": [corrupt]},
                                  {"id": "shorthand-without-a-permit", "snapshot": {},
                                   "steps": [{"void": {"permit_id": "p-b", "work_id": "W-A"}}, corrupt]}]}
        self.assertEqual(gate.run_document(document), [(label, True, []) for label in launch_labels(document)])
        self.assertReplayHolds(document)

    def test_the_void_shorthand_takes_the_run_of_the_first_well_formed_permit_line(self):
        # A damaged line with the id comes first, of another task (launch warns and skips it) and naming a usable run of
        # its own. The shorthand takes the run of the well-formed line after it, so the void releases that permit;
        # taken from the damaged line it would name another run and release nothing.
        damaged = [("unknown role", permit_line("p-b", "W-C", role="author", run_id="run-x")),
                   ("odd family", permit_line("p-b", "W-C", family=["engine-beta"], run_id="run-x")),
                   ("undocumented field", permit_line("p-b", "W-C", run_id="run-x", note="synthetic")),
                   ("no exception_id", without(permit_line("p-b", "W-C", run_id="run-x"), "exception_id"))]
        shorthand = {"permit_id": "p-b", "work_id": "W-A"}
        counted = {"request": writer("engine-alpha"),
                   "expect": {"allowed": False, "codes": ["AUTHOR-LOCK-MISMATCH"], "authors_before": ["engine-beta"]}}
        cancelled = {"request": writer("engine-alpha"),
                     "expect": {"allowed": True, "codes": [], "authors_before": [],
                                "lock_before": {"state": "none", "family": None}}}
        for kind, line in damaged:
            ledger = [line, permit_line("p-b", run_id="run-b")]
            with self.subTest(damaged=kind):
                self.assertFalse(well_formed_permit(line))
                self.assertEqual(expand_void(shorthand, ledger)["run_id"], "run-b")
                document = {**vectors(), "vectors": [],
                            "sequences": [{"id": "shorthand-after-a-damaged-line", "snapshot": {"permits": ledger},
                                           "steps": [counted, {"void": shorthand}, cancelled]}]}
                self.assertEqual(gate.run_document(document), [(label, True, []) for label in launch_labels(document)])
                self.assertReplayHolds(document)


class DecisionTests(unittest.TestCase):
    def test_inputs_are_never_modified_and_the_result_is_deterministic(self):
        snapshot, req, pol = beta_wrote(), request(), policy()
        before = copy.deepcopy((snapshot, req, pol))
        first = gate.evaluate(req, snapshot, pol)
        self.assertEqual(gate.evaluate(req, snapshot, pol), first)
        gate.issue_permit(req, snapshot, pol, "p-1")
        self.assertEqual((snapshot, req, pol), before)

    def test_ack_never_unlocks_and_comes_after_the_hard_decision(self):
        for ack in ("W-A:engine-alpha:code", None, "W-A:engine-beta:code"):
            with self.subTest(ack=ack):
                result = gate.evaluate(request(ack=ack), beta_wrote(), policy())
                self.assertEqual(result["codes"], ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
        result = gate.evaluate(request(ack="W-A:engine-beta:code"), {}, policy())
        self.assertEqual((result["code"], result["reason"]), ("AUTHOR-LAUNCH-DENIED", "ack"))
        self.assertTrue(gate.evaluate(request(ack=None), {}, policy(ack_required=False))["allowed"])

    def test_source_structure_errors_refuse(self):
        cases = [({"registry": []}, "AUTHOR-SOURCE-REGISTRY-FORMAT"),
                 ({"registry": {"parents": []}}, "AUTHOR-SOURCE-REGISTRY-FORMAT"),
                 ({"registry": {"unknown": {}}}, "AUTHOR-SOURCE-REGISTRY-FORMAT"),
                 ({"runs": {}}, "AUTHOR-SOURCE-LEDGER-FORMAT"),
                 ({"runs": ["broken"]}, "AUTHOR-SOURCE-LEDGER-FORMAT"),
                 ({"permits": {}}, "AUTHOR-PERMIT-FORMAT"),
                 ({"permits": ["broken"]}, "AUTHOR-PERMIT-FORMAT"),
                 ({"unknown": []}, "AUTHOR-LAUNCH-DENIED")]
        for snapshot, code in cases:
            with self.subTest(snapshot=snapshot):
                result = gate.evaluate(request(), snapshot, policy())
                self.assertEqual((result["allowed"], result["codes"]), (False, [code]))

    def test_unhashable_or_odd_values_fail_closed_without_raising(self):
        cases = [
            ({"runs": [{"work_id": "W-A", "engine": ["engine-beta"], "role": "code"}]}, "AUTHOR-SOURCE-LEDGER-ENTRY"),
            ({"runs": [{"work_id": "W-A", "engine": "engine-beta", "role": "code",
                        "actual_engine_families": [["engine-beta"]]}]}, "AUTHOR-SOURCE-LEDGER-ENTRY"),
            ({"runs": [{"work_id": ["W-A"], "engine": "engine-beta"}]}, None),
            ({"permits": [{"type": "permit", "permit_id": "p", "work_id": "W-A", "family": ["x"], "role": "code",
                           "exception_id": None}]}, "AUTHOR-PERMIT-FORMAT"),
            ({"permits": [{"type": "permit", "work_id": ["W-A"]}]}, None),
            ({"registry": {"writer_locks": {"W-A": ["engine-alpha"]}}}, "AUTHOR-SOURCE-REGISTRY-ENTRY"),
            ({"registry": {"authors": {"W-A": [["engine-beta"]]}}}, "AUTHOR-SOURCE-REGISTRY-ENTRY"),
            ({"registry": {"high_risk": [["W-A"]]}}, "AUTHOR-SOURCE-REGISTRY-FORMAT"),
            ({"unavailable": [["runs"]]}, "AUTHOR-LAUNCH-DENIED"),
            ({"adhoc": {"W-P": ["D1"]}}, "AUTHOR-LAUNCH-DENIED")]
        for snapshot, code in cases:
            with self.subTest(snapshot=snapshot):
                result = gate.evaluate(request(), snapshot, policy())
                if code is None:
                    self.assertTrue(result["allowed"], result)
                    self.assertTrue(result["warnings"])
                else:
                    self.assertEqual((result["allowed"], result["codes"]), (False, [code]))
        for odd in ({"model_families": {"m": ["engine-alpha"]}}, {"high_risk_pair": [["a"], ["b"]]},
                    {"reviewers": {"engine-alpha": ["engine-alpha"]}}, {"probe": {}}, {"ack_required": 1}):
            with self.subTest(policy=odd):
                self.assertEqual(gate.evaluate(request(), {}, policy(**odd))["codes"], ["AUTHOR-POLICY"])
        for odd in ([], {"engine": "engine-alpha"}, request(engine="engine-delta"), request(role="writer"),
                    request(work_id="W A"), request(probe="yes"), request(cwd="somewhere"), request(model=7)):
            with self.subTest(request=odd):
                self.assertEqual(gate.evaluate(odd, {}, policy())["codes"], ["AUTHOR-LAUNCH-DENIED"])

    def test_malformed_approvals_are_one_format_refusal(self):
        base = approval("EXC-W-A-1")
        for field, value in (("acknowledges", [1, "second_family_becomes_author"]), ("max_uses", 2),
                             ("existing_families", ["engine-beta", "engine-beta"]), ("purpose", "probe"),
                             ("not_before", "2026-01-01T00:00:00"), ("lock_family", "human"), ("role", "review"),
                             ("approval_source", "line\nbreak"), ("input_sha256", "*")):
            with self.subTest(field=field):
                document = {"version": 1, "approvals": [{**base, field: value}], "revoked": []}
                result = gate.evaluate(request(exception_id="EXC-W-A-1", now="2026-01-02T00:00:00+00:00"),
                                       {**beta_wrote(), "exceptions": document}, policy())
                self.assertEqual(result["code"], "AUTHOR-EXCEPTION-FORMAT")
        result = gate.evaluate(request(exception_id="bad id"), beta_wrote(), policy())
        self.assertEqual(result["code"], "AUTHOR-EXCEPTION-FORMAT")

    def test_exception_time_must_be_provable(self):
        snapshot = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        for now in (None, "2026-01-02", "2026-01-02T00:00:00", "2026-01-03T00:00:00+00:00"):
            with self.subTest(now=now):
                result = gate.evaluate(request(exception_id="EXC-W-A-1", now=now), snapshot, policy())
                self.assertEqual(result["code"], "AUTHOR-EXCEPTION-EXPIRED")

    def test_exception_times_compare_as_instants_written_as_z_or_an_offset(self):
        # The window is [not_before, expires_at) (contract section 7). Z is UTC on every supported Python, 3.10
        # included: the approval reads the same written either way, and so does the launch's time at each boundary.
        snapshot = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        offsets = approval("EXC-W-A-1")
        zulu = {**offsets, "not_before": "2026-01-01T00:00:00Z", "expires_at": "2026-01-03T00:00:00Z"}
        expired = (False, ["AUTHOR-EXCEPTION-EXPIRED", "AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"], None)
        times = (("2026-01-01T08:00:00+08:00", True), ("2026-01-02T23:59:59Z", True), ("2025-12-31T23:59:59Z", False),
                 ("2026-01-03T00:00:00Z", False), ("2026-01-02T19:00:00-05:00", False))
        for label, item in (("offsets", offsets), ("Z", zulu)):
            exceptions = {"version": 1, "approvals": [item], "revoked": []}
            for now, admitted in times:
                with self.subTest(approval=label, now=now):
                    result = gate.evaluate(request(exception_id="EXC-W-A-1", now=now),
                                           {**snapshot, "exceptions": exceptions}, policy())
                    self.assertEqual((result["allowed"], result["codes"], result["exception_id"]),
                                     (True, [], "EXC-W-A-1") if admitted else expired)

    def test_business_input_is_the_first_probe_diagnostic(self):
        # Contract section 4: business input (step 2) is judged before the purpose (step 3) and the probe's identity
        # and isolation (step 8). Each case is refused under another code without it, and under PROBE-INPUT with it.
        adhoc = {"adhoc": {"W-P": {"day": "D1", "agent": "代码员"}}}
        probe = {"engine": "engine-alpha", "role": "other", "work_id": "W-P", "probe": True, "business_input": True,
                 "agent": "代码员", "today": "D1"}
        for label, changes, otherwise in (("purpose work", {"purpose": "work"}, "PROBE-PURPOSE-CONFLICT"),
                                          ("formal task", {"work_id": "W-A"}, "PROBE-IDENTITY"),
                                          ("home unobserved", {}, "PROBE-ISOLATION-UNVERIFIED")):
            with self.subTest(case=label):
                req = {**probe, **changes}
                self.assertEqual(gate.evaluate({**req, "business_input": False}, adhoc, policy())["codes"], [otherwise])
                self.assertEqual(gate.evaluate(req, adhoc, policy())["codes"], ["PROBE-INPUT"])

    def test_unknown_stage_is_a_caller_error(self):
        with self.assertRaises(ValueError):
            gate.evaluate(request(), {}, policy(), stage="late")


class PermitLedgerTests(unittest.TestCase):
    """Duplicated or reordered permit-ledger lines, judged at launch (contract sections 3, 4 and 8)."""

    SHAPE = ("allowed", "code", "codes", "missing_approval", "authors_before", "lock_before")

    def assertFormatRefusal(self, req, snapshot):
        # A duplicated id is refused before any author is counted, like any other corrupt line on the linked set.
        broken = {**snapshot, "permits": [{"type": "permit", "work_id": req["work_id"]}]}
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(req, snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"]), (False, ["AUTHOR-PERMIT-FORMAT"]))
                reference = gate.evaluate(req, broken, policy(), stage)
                self.assertEqual({key: result[key] for key in self.SHAPE}, {key: reference[key] for key in self.SHAPE})
        out = gate.issue_permit(req, snapshot, policy(), "p-new")
        self.assertIsNone(out["permit"])
        self.assertEqual(out["refusal"]["codes"], ["AUTHOR-PERMIT-FORMAT"])

    def test_a_duplicated_permit_id_on_the_linked_set_is_corrupt(self):
        high, linked = {"high_risk": ["W-A"]}, {"parents": {"W-A-CHILD": ["W-A"]}}
        beta, alpha = permit_line("p-0"), permit_line("p-0", family="engine-alpha")
        review = permit_line("p-r", family="engine-gamma", role="review")
        cases = [
            # The void between the copies would otherwise erase engine-beta and admit a second family.
            ("void between copies", {"registry": high, "permits": [beta, void_line("p-0"), dict(beta)]},
             writer("engine-alpha")),
            ("identical copies", {"registry": high, "permits": [alpha, dict(alpha)]}, writer("engine-alpha")),
            ("copies disagree", {"permits": [alpha, beta]}, writer("engine-alpha")),
            ("one copy on a linked task", {"registry": linked, "permits": [permit_line("p-9", "W-C"),
                                                                           permit_line("p-9", "W-A-CHILD")]},
             writer("engine-alpha")),
            ("launch from the linked task", {"registry": linked, "permits": [beta, dict(beta)]},
             writer("engine-alpha", "W-A-CHILD")),
            ("review permits", {**beta_wrote(high=False), "permits": [review, dict(review)]}, writer("engine-beta")),
            ("review launch", {**beta_wrote(high=False), "permits": [beta, dict(beta)]}, reviewer("engine-alpha")),
        ]
        for label, snapshot, req in cases:
            with self.subTest(case=label):
                self.assertFormatRefusal(req, snapshot)

    def test_a_duplicated_permit_id_on_unrelated_work_only_warns(self):
        unrelated = [permit_line("p-9", "W-C"), void_line("p-9", "W-C"), permit_line("p-9", "W-C")]
        cases = [({"registry": {"high_risk": ["W-A"]}, "permits": unrelated}, True, [], [],
                  {"state": "none", "family": None}),
                 ({"permits": unrelated + [permit_line("p-1")]}, False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"],
                  {"state": "locked", "family": "engine-beta"})]
        for snapshot, allowed, codes, authors, lock in cases:
            for stage in ("early", "permit"):
                with self.subTest(allowed=allowed, stage=stage):
                    result = gate.evaluate(writer("engine-alpha"), snapshot, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"], result["lock_before"]),
                                     (allowed, codes, authors, lock))
                    self.assertTrue(result["warnings"])
        out = gate.issue_permit(writer("engine-alpha"), cases[0][0], policy(), "p-new")
        self.assertEqual((out["permit"]["authors_before"], out["refusal"]), ([], None))
        # The same lines are corrupt for the task they name, and for any set that comes to include it.
        self.assertFormatRefusal(writer("engine-alpha", "W-C"), {"permits": unrelated})
        self.assertFormatRefusal(writer("engine-alpha"), {"registry": {"parents": {"W-C": ["W-A"]}}, "permits": unrelated})

    def test_a_void_only_cancels_a_permit_listed_before_it(self):
        # The void names the permit's own run, so only the order decides.
        permit, void = permit_line("p-0", run_id="run-0"), void_line("p-0", run_id="run-0")
        cases = [("void first", {"permits": [void, permit]}, False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"]),
                 ("void first, high risk", {"registry": {"high_risk": ["W-A"]}, "permits": [void, permit]}, False,
                  ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"], ["engine-beta"]),
                 ("void after", {"permits": [permit, void]}, True, [], [])]
        for label, snapshot, allowed, codes, authors in cases:
            for stage in ("early", "permit"):
                with self.subTest(case=label, stage=stage):
                    result = gate.evaluate(writer("engine-alpha"), snapshot, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"]),
                                     (allowed, codes, authors))


class ReviewPermitTests(unittest.TestCase):
    """Review launches at the permit stage: the review gate, the resolved model family and the permit write."""

    def test_an_unwritable_permit_ledger_refuses_a_review_too(self):
        for risk, snapshot in (("normal", beta_wrote(high=False)), ("high", beta_wrote())):
            req, unwritable = reviewer("engine-alpha", risk), {**snapshot, "unavailable": ["permit_write"]}
            with self.subTest(risk=risk):
                self.assertTrue(gate.evaluate(req, snapshot, policy(), "permit")["allowed"])
                # The early check writes nothing, so only the authoritative permit stage can fail the write.
                self.assertTrue(gate.evaluate(req, unwritable, policy(), "early")["allowed"])
                result = gate.evaluate(req, unwritable, policy(), "permit")
                self.assertEqual((result["allowed"], result["codes"], result["missing_approval"], result["affects_lock"]),
                                 (False, ["AUTHOR-PERMIT-WRITE"], None, False))
                out = gate.issue_permit(req, unwritable, policy(), "p-review")
                self.assertIsNone(out["permit"])
                self.assertEqual((out["refusal"]["codes"], out["refusal"]["role"]), (["AUTHOR-PERMIT-WRITE"], "review"))
        # Writers already behave this way; the rule does not depend on the role.
        self.assertEqual(gate.evaluate(request(), {"unavailable": ["permit_write"]}, policy(), "permit")["codes"],
                         ["AUTHOR-PERMIT-WRITE"])

    def test_the_review_gate_answers_before_the_permit_write(self):
        unwritable = {**beta_wrote(high=False), "unavailable": ["permit_write"]}
        result = gate.evaluate(reviewer("engine-beta"), unwritable, policy(), "permit")
        self.assertEqual((result["codes"], result["reason"]), (["AUTHOR-LAUNCH-DENIED"], "review-author"))

    def test_a_review_model_of_another_family_is_refused_before_launch(self):
        snapshot = beta_wrote(high=False)
        self.assertTrue(gate.evaluate(reviewer("engine-gamma", model="gamma-review"), snapshot, policy(), "permit")["allowed"])
        foreign = reviewer("engine-gamma", model="alpha-code")
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(foreign, snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"], result["missing_approval"]),
                                 (False, ["AUTHOR-FAMILY-PREFLIGHT"], None))
        self.assertIsNone(gate.issue_permit(foreign, snapshot, policy(), "p-review")["permit"])
        # A model that resolves to the author's own family is refused as well, by either of the two rules.
        author_model = reviewer("engine-alpha", model="beta-review")
        for stage in ("early", "permit"):
            with self.subTest(stage=stage, model="beta-review"):
                result = gate.evaluate(author_model, snapshot, policy(), stage)
                self.assertFalse(result["allowed"])
                self.assertIn(result["code"], ("AUTHOR-FAMILY-PREFLIGHT", "AUTHOR-LAUNCH-DENIED"))
                self.assertIsNone(result["missing_approval"])
        self.assertIsNone(gate.issue_permit(author_model, snapshot, policy(), "p-review")["permit"])

    def test_a_high_risk_review_family_must_be_provable(self):
        snapshot = beta_wrote()
        unprovable = reviewer("engine-alpha", "high", model="mystery-model", harness="harness-shared")
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(unprovable, snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"], result["missing_approval"]),
                                 (False, ["AUTHOR-FAMILY-UNPROVABLE"], None))
        self.assertIsNone(gate.issue_permit(unprovable, snapshot, policy(), "p-review")["permit"])
        # The early check may run before the model is resolved; a single-family harness proves an unlisted model.
        self.assertTrue(gate.evaluate(reviewer("engine-alpha", "high", harness="harness-shared"), snapshot, policy(),
                                      "early")["allowed"])
        self.assertTrue(gate.evaluate(reviewer("engine-alpha", "high", model="mystery-model"), snapshot, policy(),
                                      "permit")["allowed"])

    def test_a_review_permit_names_the_engine_its_delivery_is_checked_against(self):
        snapshot = beta_wrote()
        out = gate.issue_permit(reviewer("engine-alpha", "high", model="alpha-code", run_id="run-review"), snapshot,
                                policy(), "p-review")
        permit = out["permit"]
        self.assertEqual((permit["family"], permit["role"], permit["model"], permit["risk"], permit["authors_before"]),
                         ("engine-alpha", "review", "alpha-code", "high", ["engine-beta"]))
        row = run_row(out)
        self.assertEqual(gate.permit_evidence(row, [row], [permit]), ("verified", []))
        for changed in ({"actual_engine_families": ["engine-beta"]}, {"engine": "engine-beta"},
                        {"actual_engine_families": ["engine-alpha", "engine-beta"]}):
            with self.subTest(changed=changed):
                other = {**row, **changed}
                self.assertEqual(gate.permit_evidence(other, [other], [permit])[0], "invalid")
        after = gate.evaluate(writer("engine-beta"), {**snapshot, "permits": [permit]}, policy(), "permit")
        self.assertEqual((after["allowed"], after["authors_before"]), (True, ["engine-beta"]))


class WriterResumeTests(unittest.TestCase):
    PAIR = ["engine-alpha", "engine-beta"]
    OTHER = {"engine-alpha": "engine-beta", "engine-beta": "engine-alpha"}

    def assertRefusedEverywhere(self, req, snapshot, codes, pol=None):
        pol = policy() if pol is None else pol
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(req, snapshot, pol, stage)
                self.assertEqual((result["allowed"], result["codes"]), (False, codes))
        out = gate.issue_permit(req, snapshot, pol, "p-refused")
        self.assertIsNone(out["permit"])
        self.assertEqual(out["refusal"]["codes"], codes)

    def test_registered_original_writer_resumes(self):
        for family in self.PAIR:
            for scope in ("all", "high"):
                with self.subTest(family=family, scope=scope):
                    snapshot, pol = both_wrote(writer_locks={"W-A": family}), policy(writer_lock_scope=scope)
                    for stage in ("early", "permit"):
                        result = gate.evaluate(writer(family), snapshot, pol, stage)
                        self.assertEqual((result["allowed"], result["codes"], result["missing_approval"]), (True, [], None))
                        self.assertEqual((result["risk"], result["authors_before"], result["lock_before"]),
                                         ("high", self.PAIR, {"state": "locked", "family": family}))
                    out = gate.issue_permit(writer(family, run_id="run-r"), snapshot, pol, "p-r")
                    self.assertIsNone(out["refusal"])
                    permit = out["permit"]
                    self.assertEqual((permit["family"], permit["risk"], permit["authors_before"], permit["lock_before"],
                                      permit["exception_id"]),
                                     (family, "high", self.PAIR, {"state": "locked", "family": family}, None))

    def test_neither_the_other_nor_a_third_family_takes_over(self):
        for family, other in self.OTHER.items():
            for scope in ("all", "high"):
                with self.subTest(family=family, scope=scope):
                    snapshot, pol = both_wrote(writer_locks={"W-A": family}), policy(writer_lock_scope=scope)
                    self.assertRefusedEverywhere(writer(other), snapshot,
                                                 ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"], pol)
                    self.assertEqual(gate.evaluate(writer(other), snapshot, pol)["missing_approval"], "lock_exception")
                    self.assertRefusedEverywhere(writer("engine-gamma", model="gamma-code"), snapshot,
                                                 ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"], pol)

    def test_registration_on_a_linked_task_covers_the_whole_set(self):
        snapshot = {"registry": {"high_risk": ["W-A-CHILD"], "parents": {"W-A-CHILD": ["W-A"]},
                                 "writer_locks": {"W-A": "engine-alpha"}},
                    "runs": [{"work_id": "W-A", "engine": "engine-alpha", "role": "code"},
                             {"work_id": "W-A-CHILD", "engine": "engine-beta", "role": "code"}]}
        for work_id in ("W-A", "W-A-CHILD"):
            with self.subTest(work_id=work_id):
                self.assertRefusedEverywhere(writer("engine-beta", work_id), snapshot,
                                             ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"])
                result = gate.evaluate(writer("engine-alpha", work_id), snapshot, policy(), "permit")
                self.assertEqual((result["allowed"], result["linked_ids"]), (True, ["W-A", "W-A-CHILD"]))

    def test_no_trusted_unambiguous_registration_means_no_resumption(self):
        dual = ["AUTHOR-LAUNCH-DUAL-EXISTING"]
        claimed = both_wrote()
        claimed["runs"][1] = {**claimed["runs"][1], "writer_lock": "engine-alpha", "original_writer": True}
        linked = {"parents": {"W-A-CHILD": ["W-A"]}}
        cases = [
            ("absent", both_wrote(), writer("engine-alpha"), ["AUTHOR-LOCK-UNKNOWN"] + dual),
            ("run-row claim", claimed, writer("engine-alpha"), ["AUTHOR-LOCK-UNKNOWN"] + dual),
            ("request claim", both_wrote(), writer("engine-alpha", original_writer="engine-alpha"),
             ["AUTHOR-LAUNCH-DENIED"]),
            ("unlinked task", both_wrote(writer_locks={"W-C": "engine-alpha"}), writer("engine-alpha"),
             ["AUTHOR-LOCK-UNKNOWN"] + dual),
            ("untrusted", {**both_wrote(), "log_registry": {"writer_locks": {"W-A": "engine-alpha"}}},
             writer("engine-alpha"), ["AUTHOR-SOURCE-REGISTRY-ENTRY"]),
            ("untrusted agreeing", {**both_wrote(writer_locks={"W-A": "engine-alpha"}),
                                    "log_registry": {"writer_locks": {"W-A": "engine-alpha"}}},
             writer("engine-alpha"), ["AUTHOR-SOURCE-REGISTRY-ENTRY"]),
            ("unreadable", {**both_wrote(writer_locks={"W-A": "engine-alpha"}), "unavailable": ["registry"]},
             writer("engine-alpha", risk="high"), ["AUTHOR-SOURCE-REGISTRY-READ"]),
            ("unknown family", both_wrote(writer_locks={"W-A": "engine-delta"}), writer("engine-alpha"),
             ["AUTHOR-SOURCE-REGISTRY-ENTRY"]),
            ("conflict alpha", both_wrote(**linked, writer_locks={"W-A": "engine-alpha", "W-A-CHILD": "engine-beta"}),
             writer("engine-alpha"), ["AUTHOR-LOCK-CONFLICT"] + dual),
            ("conflict beta", both_wrote(**linked, writer_locks={"W-A": "engine-alpha", "W-A-CHILD": "engine-beta"}),
             writer("engine-beta", "W-A-CHILD"), ["AUTHOR-LOCK-CONFLICT"] + dual),
            ("never wrote", both_wrote(writer_locks={"W-A": "engine-gamma"}),
             writer("engine-gamma", model="gamma-code"), dual),
        ]
        for label, snapshot, req, codes in cases:
            with self.subTest(case=label):
                self.assertRefusedEverywhere(req, snapshot, codes)

    def test_registration_does_not_let_a_family_become_the_second_author(self):
        snapshot = {**beta_wrote(), "registry": {"high_risk": ["W-A"], "writer_locks": {"W-A": "engine-alpha"}}}
        self.assertRefusedEverywhere(writer("engine-alpha"), snapshot, ["AUTHOR-LAUNCH-SECOND-FAMILY"])

    def test_neither_author_regains_review_before_or_after_resuming(self):
        snapshot = both_wrote(writer_locks={"W-A": "engine-alpha"})
        # A resumed write as the executor records it; vectors cover the permit the reference itself issues.
        permit = {"type": "permit", "permit_id": "p-r", "work_id": "W-A", "family": "engine-alpha", "role": "code",
                  "exception_id": None}
        resumed = {**snapshot, "permits": [permit],
                   "runs": snapshot["runs"] + [{"work_id": "W-A", "engine": "engine-alpha", "role": "code",
                                                "run_id": "run-r", "actual_engine_families": ["engine-alpha"]}]}
        reasons = {"engine-alpha": "review-author", "engine-beta": "review-author",
                   "engine-gamma": "review-high-risk-family"}
        for label, state in (("before", snapshot), ("after", resumed)):
            for engine, reason in reasons.items():
                with self.subTest(state=label, engine=engine):
                    req = reviewer(engine, "high")
                    result = gate.evaluate(req, state, policy(), "permit")
                    self.assertEqual((result["allowed"], result["codes"], result["reason"]),
                                     (False, ["AUTHOR-LAUNCH-DENIED"], reason))
                    self.assertIsNone(gate.issue_permit(req, state, policy(), "p-review")["permit"])
        self.assertRefusedEverywhere(writer("engine-beta"), resumed,
                                     ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"])

    def test_resuming_leaves_authors_and_lock_unchanged(self):
        snapshot = both_wrote(writer_locks={"W-A": "engine-alpha"})
        out = gate.issue_permit(writer("engine-alpha", run_id="run-r", model="alpha-code"), snapshot, policy(), "p-r")
        self.assertIsNotNone(out["permit"], out["result"]["codes"])
        again = gate.evaluate(writer("engine-alpha"), {**snapshot, "permits": [out["permit"]]}, policy(), "permit")
        self.assertEqual((again["allowed"], again["authors_before"], again["lock_before"]),
                         (True, self.PAIR, {"state": "locked", "family": "engine-alpha"}))

    def test_the_original_writer_keeps_resuming_with_verified_delivery(self):
        snapshot = {**both_wrote(writer_locks={"W-A": "engine-alpha"}), "permits": []}
        rows = []
        for number in (1, 2, 3):
            with self.subTest(resumption=number):
                out = gate.issue_permit(writer("engine-alpha", run_id="run-r%d" % number, model="alpha-code"),
                                        snapshot, policy(), "p-r%d" % number)
                self.assertIsNotNone(out["permit"], out["result"]["codes"])
                self.assertEqual((out["permit"]["authors_before"], out["permit"]["lock_before"],
                                  out["permit"]["exception_id"]),
                                 (self.PAIR, {"state": "locked", "family": "engine-alpha"}, None))
                rows.append(run_row(out))
                snapshot = {**snapshot, "permits": snapshot["permits"] + [out["permit"]],
                            "runs": snapshot["runs"] + [rows[-1]]}
                self.assertRefusedEverywhere(writer("engine-beta"), snapshot,
                                             ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"])
        for row in rows:
            self.assertEqual(gate.permit_evidence(row, rows, snapshot["permits"]), ("verified", []))
        # A duplicated permit line is corruption: the registration does not paper over it.
        corrupt = {**snapshot, "permits": snapshot["permits"] + [dict(snapshot["permits"][-1])]}
        self.assertRefusedEverywhere(writer("engine-alpha"), corrupt, ["AUTHOR-PERMIT-FORMAT"])
        self.assertEqual(gate.permit_evidence(rows[-1], rows, corrupt["permits"])[0], "invalid")

    def test_normal_risk_with_a_registered_lock_is_unchanged(self):
        snapshot = both_wrote(high=False, writer_locks={"W-A": "engine-alpha"})
        result = gate.evaluate(writer("engine-alpha"), snapshot, policy())
        self.assertEqual((result["allowed"], result["missing_approval"], result["exception_id"]), (True, None, None))
        self.assertRefusedEverywhere(writer("engine-beta"), snapshot, ["AUTHOR-LOCK-MISMATCH"])
        result = gate.evaluate(writer("engine-beta"), snapshot, policy(writer_lock_scope="high"), "permit")
        self.assertEqual((result["allowed"], result["risk"]), (True, "normal"))

    def test_an_empty_stated_risk_is_refused_rather_than_read_as_omitted(self):
        # "" is written but is neither normal nor high (contract section 6); a managed high risk does not fill it in.
        for label, high, risk in (("normal", False, "normal"), ("managed high", True, "high")):
            with self.subTest(task=label):
                snapshot = both_wrote(high=high, writer_locks={"W-A": "engine-alpha"})
                self.assertRefusedEverywhere(writer("engine-alpha", risk=""), snapshot, ["AUTHOR-LAUNCH-DENIED"])
                self.assertEqual(gate.evaluate(writer("engine-alpha", risk=""), snapshot, policy())["reason"],
                                 "risk-invalid")
                # The same original writer leaving the risk out still resumes.
                result = gate.evaluate(writer("engine-alpha"), snapshot, policy(), "permit")
                self.assertEqual((result["allowed"], result["risk"]), (True, risk))


class ResumeEvidenceTrustTests(unittest.TestCase):
    """The original writer resumes a high-risk set both pair families wrote only on trusted evidence that covers the
    requested task (contract section 5): the managed writer lock, and the writer's own author record (a run, a permit
    line or a managed registry entry), each on that task or on one the managed registry's parents link to it. The log
    registry's parents and engine authors still widen the set and its history, so whatever they bring in still refuses
    (a lock, a conflict, a second author), but neither carries in a lock or an author record that resumes. In every
    snapshot here W-A is high risk in the managed registry and engine-beta has written it."""

    PAIR = ["engine-alpha", "engine-beta"]
    LOCKED = {"state": "locked", "family": "engine-alpha"}
    DUAL = ["AUTHOR-LAUNCH-DUAL-EXISTING"]
    # The approval each primary code below needs (README, outputs), restated here.
    MISSING = {"AUTHOR-LAUNCH-DUAL-EXISTING": "second_family_exception",
               "AUTHOR-LAUNCH-SECOND-FAMILY": "second_family_exception", "AUTHOR-LOCK-MISMATCH": "lock_exception",
               "AUTHOR-LOCK-CONFLICT": "writer_lock_reconciliation"}
    # engine-alpha's author record, from each source the launch counts (contract section 2, author families A).
    KINDS = ("run", "failed run, role other", "in-flight permit", "older permit line", "managed author")
    # Parents joining W-A-CHILD to W-A, either way round, as a list or as a single id.
    LINKS = ({"W-A-CHILD": ["W-A"]}, {"W-A": "W-A-CHILD"})
    # (managed lock on, engine-alpha's record on): at least one of them on W-A-CHILD, so only the link reaches it.
    ACROSS = (("W-A", "W-A-CHILD"), ("W-A-CHILD", "W-A"), ("W-A-CHILD", "W-A-CHILD"))

    def snapshot(self, lock_on="W-A", alpha_on="W-A", kind="run", link=None, parents=LINKS[0]):
        """The managed writer lock engine-alpha on LOCK_ON and engine-alpha's author record of KIND (None: no record)
        on ALPHA_ON; when LINK names a registry (registry or log_registry), PARENTS there join W-A-CHILD to W-A."""
        registry = {"high_risk": ["W-A"], "writer_locks": {lock_on: "engine-alpha"}}
        snapshot = {"registry": registry, "runs": [{"work_id": "W-A", "engine": "engine-beta", "role": "code"}],
                    "permits": []}
        if kind == "run":
            snapshot["runs"].append({"work_id": alpha_on, "engine": "engine-alpha", "role": "code"})
        elif kind == "failed run, role other":
            snapshot["runs"].append({"work_id": alpha_on, "engine": "engine-alpha", "role": "other", "result": "failed"})
        elif kind == "in-flight permit":
            snapshot["permits"].append(permit_line("p-alpha", alpha_on, "engine-alpha", run_id="run-alpha"))
        elif kind == "older permit line":
            snapshot["permits"].append(permit_line("p-alpha", alpha_on, "engine-alpha"))
        elif kind == "managed author":
            registry["authors"] = {alpha_on: ["engine-alpha"]}
        if link is not None:
            snapshot.setdefault(link, {})["parents"] = parents
        return snapshot

    def assertDecides(self, req, snapshot, codes, linked, authors=PAIR, lock=LOCKED):
        """REQ on SNAPSHOT at both stages: admitted when CODES is empty, else refused with exactly CODES, over the
        facts given; and issue_permit issues a permit with those facts exactly when admitted."""
        missing = self.MISSING[codes[0]] if codes else None
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(req, snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"], result["missing_approval"], result["risk"],
                                  result["linked_ids"], result["authors_before"], result["lock_before"]),
                                 (not codes, codes, missing, "high", linked, authors, lock))
        out = gate.issue_permit(req, snapshot, policy(), "p-new")
        if codes:
            self.assertIsNone(out["permit"])
            self.assertEqual(out["refusal"]["codes"], codes)
            return
        self.assertIsNone(out["refusal"], out["result"]["codes"])
        permit = out["permit"]
        self.assertEqual((permit["family"], permit["risk"], permit["linked_ids_sha256"], permit["authors_before"],
                          permit["lock_before"], permit["exception_id"]),
                         (req["engine"], "high", linked_digest(linked), authors, lock, None))

    def test_trusted_evidence_on_the_task_or_across_managed_parents_resumes(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind, link=None):
                self.assertDecides(writer("engine-alpha"), self.snapshot(kind=kind), [], ["W-A"])
            for lock_on, alpha_on in (("W-A", "W-A"),) + self.ACROSS:
                for parents in self.LINKS:
                    snapshot = self.snapshot(lock_on, alpha_on, kind, "registry", parents)
                    with self.subTest(kind=kind, lock_on=lock_on, alpha_on=alpha_on, parents=parents):
                        self.assertDecides(writer("engine-alpha"), snapshot, [], ["W-A", "W-A-CHILD"])

    def test_a_lock_or_author_record_the_log_registry_links_in_does_not_resume(self):
        # The same records as above, joined by the log registry's parents instead: the set is still dual-authored and
        # still locked by the managed lock, but nothing that covers W-A through trusted links shows who resumes.
        for kind in self.KINDS:
            for lock_on, alpha_on in self.ACROSS:
                for parents in self.LINKS:
                    snapshot = self.snapshot(lock_on, alpha_on, kind, "log_registry", parents)
                    with self.subTest(kind=kind, lock_on=lock_on, alpha_on=alpha_on, parents=parents):
                        self.assertDecides(writer("engine-alpha"), snapshot, self.DUAL, ["W-A", "W-A-CHILD"])

    def test_a_log_registry_author_claim_counts_but_never_resumes(self):
        # The log registry may add engine authors (contract section 2): its claim that engine-alpha wrote makes the set
        # dual-authored, but it is no trusted record of the writer, on the task or on a task linked either way.
        def claimed(task, link=None):
            snapshot = self.snapshot(kind=None, link=link)
            snapshot.setdefault("log_registry", {})["authors"] = {task: ["engine-alpha"]}
            return snapshot

        for label, snapshot, linked in (("on the task", claimed("W-A"), ["W-A"]),
                                        ("on a managed-linked task", claimed("W-A-CHILD", "registry"), ["W-A", "W-A-CHILD"]),
                                        ("on a log-linked task", claimed("W-A-CHILD", "log_registry"),
                                         ["W-A", "W-A-CHILD"])):
            with self.subTest(claim=label):
                self.assertDecides(writer("engine-alpha"), snapshot, self.DUAL, linked)
        # Beside engine-alpha's own run on the task, the same claim neither adds nor takes away anything.
        snapshot = {**self.snapshot(), "log_registry": {"authors": {"W-A": ["engine-alpha"]}}}
        self.assertDecides(writer("engine-alpha"), snapshot, [], ["W-A"])

    def test_every_hop_to_the_writer_record_must_be_managed(self):
        # W-A -- W-A-CHILD -- W-A-CHILD-2, each hop's parents in either registry; the managed lock and engine-alpha's run
        # are on W-A-CHILD-2. They cover a requested task only over managed hops; on W-A-CHILD-2 itself they always do,
        # however engine-beta's history on W-A is linked in.
        linked = ["W-A", "W-A-CHILD", "W-A-CHILD-2"]
        for first in ("registry", "log_registry"):
            for second in ("registry", "log_registry"):
                snapshot = {"registry": {"high_risk": ["W-A"], "writer_locks": {"W-A-CHILD-2": "engine-alpha"}},
                            "runs": [{"work_id": "W-A", "engine": "engine-beta", "role": "code"},
                                     {"work_id": "W-A-CHILD-2", "engine": "engine-alpha", "role": "code"}]}
                snapshot.setdefault(first, {}).setdefault("parents", {})["W-A-CHILD"] = ["W-A"]
                snapshot.setdefault(second, {}).setdefault("parents", {})["W-A-CHILD-2"] = "W-A-CHILD"
                for work_id, managed in (("W-A", first == second == "registry"), ("W-A-CHILD", second == "registry"),
                                         ("W-A-CHILD-2", True)):
                    with self.subTest(first=first, second=second, work_id=work_id):
                        self.assertDecides(writer("engine-alpha", work_id), snapshot, [] if managed else self.DUAL,
                                           linked)

    def test_whatever_the_log_registry_links_in_still_refuses(self):
        log_linked = self.snapshot(lock_on="W-A-CHILD", link="log_registry")
        for engine, fields in (("engine-beta", {}), ("engine-gamma", {"model": "gamma-code"})):
            with self.subTest(lock="linked in", engine=engine):
                self.assertDecides(writer(engine, **fields), log_linked, ["AUTHOR-LOCK-MISMATCH"] + self.DUAL,
                                   ["W-A", "W-A-CHILD"])
        conflict = self.snapshot(link="log_registry")
        conflict["registry"]["writer_locks"] = {"W-A": "engine-alpha", "W-A-CHILD": "engine-beta"}
        for engine in self.PAIR:
            with self.subTest(lock="conflicting", engine=engine):
                self.assertDecides(writer(engine), conflict, ["AUTHOR-LOCK-CONFLICT"] + self.DUAL, ["W-A", "W-A-CHILD"],
                                   lock={"state": "conflict", "family": None})
        # Not yet dual-authored: the linked-in lock still locks, so engine-alpha writes as the first writer would.
        single = {"registry": {"high_risk": ["W-A"], "writer_locks": {"W-A-CHILD": "engine-alpha"}},
                  "log_registry": {"parents": {"W-A-CHILD": ["W-A"]}},
                  "runs": [{"work_id": "W-A-CHILD", "engine": "engine-alpha", "role": "code"}]}
        with self.subTest(lock="linked in", authors="engine-alpha only"):
            self.assertDecides(writer("engine-beta"), single, ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"],
                               ["W-A", "W-A-CHILD"], authors=["engine-alpha"])
            self.assertDecides(writer("engine-alpha"), single, [], ["W-A", "W-A-CHILD"], authors=["engine-alpha"])
        # History linked in: engine-beta's run on W-A-CHILD makes the set dual-authored. The original writer resumes on
        # its trusted lock and run of W-A, an agreeing lock linked in changes nothing, and nobody may review.
        history = self.snapshot(link="log_registry")
        history["runs"] = [{"work_id": "W-A", "engine": "engine-alpha", "role": "code"},
                           {"work_id": "W-A-CHILD", "engine": "engine-beta", "role": "code"}]
        agreeing = copy.deepcopy(history)
        agreeing["registry"]["writer_locks"]["W-A-CHILD"] = "engine-alpha"
        for label, snapshot in (("history", history), ("agreeing lock", agreeing)):
            with self.subTest(linked_in=label):
                self.assertDecides(writer("engine-alpha"), snapshot, [], ["W-A", "W-A-CHILD"])
                self.assertDecides(writer("engine-beta"), snapshot, ["AUTHOR-LOCK-MISMATCH"] + self.DUAL,
                                   ["W-A", "W-A-CHILD"])
                for engine, reason in (("engine-alpha", "review-author"), ("engine-beta", "review-author"),
                                       ("engine-gamma", "review-high-risk-family")):
                    result = gate.evaluate(reviewer(engine, "high"), snapshot, policy(), "permit")
                    self.assertEqual((result["allowed"], result["codes"], result["reason"]),
                                     (False, ["AUTHOR-LAUNCH-DENIED"], reason))

    def test_a_review_of_the_task_is_no_author_record(self):
        # Roles keep their meaning (contract section 2): engine-alpha's review of W-A makes it no author, so with the
        # managed lock alone it would become the second one.
        for label, ledger, line in (("review run", "runs", {"work_id": "W-A", "engine": "engine-alpha", "role": "review"}),
                                    ("review permit", "permits",
                                     permit_line("p-alpha", family="engine-alpha", role="review", run_id="run-alpha"))):
            snapshot = self.snapshot(kind=None)
            snapshot[ledger] = snapshot[ledger] + [line]
            with self.subTest(record=label):
                self.assertDecides(writer("engine-alpha"), snapshot, ["AUTHOR-LAUNCH-SECOND-FAMILY"], ["W-A"],
                                   authors=["engine-beta"])


class RecordTests(unittest.TestCase):
    def test_permit_record_fields_and_canonical_digest(self):
        out = gate.issue_permit(request(run_id="run-1", model="alpha-code", auth_resolved="pool-a"), {}, policy(),
                                "p-1", "2026-01-02T00:00:00+00:00", "host")
        permit = out["permit"]
        self.assertEqual(tuple(permit), gate.PERMIT_FIELDS)
        self.assertEqual(set(permit), set(PERMIT_FIELDS))
        self.assertEqual(out["permit_sha256"], canonical_sha256(permit))
        self.assertEqual((permit["policy"], permit["entry"], permit["auth_resolved"], permit["model"]),
                         ("author-launch/v2", "host", "pool-a", "alpha-code"))
        self.assertNotEqual(gate.permit_sha256({**permit, "run_id": "run-2"}), out["permit_sha256"])
        self.assertIsNone(out["refusal"])

    def test_refusal_record_fields_carry_no_prompt_or_label(self):
        req = request(run_id="run-9", task="W-A synthetic label", input_sha256="ab" * 32)
        out = gate.issue_permit(req, beta_wrote(), policy(), "p-9")
        refusal = out["refusal"]
        self.assertIsNone(out["permit"])
        self.assertEqual(tuple(refusal), gate.REFUSAL_FIELDS)
        self.assertEqual((refusal["code"], refusal["codes"], refusal["run_id"], refusal["entry"]),
                         ("AUTHOR-LOCK-MISMATCH", ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"],
                          "run-9", "host"))
        self.assertEqual(refusal["lock_before"], {"state": "locked", "family": "engine-beta"})
        text = json.dumps(refusal, ensure_ascii=False)
        self.assertNotIn("synthetic label", text)
        self.assertNotIn("ab" * 32, text)

    def test_an_audit_write_failure_still_refuses(self):
        out = gate.issue_permit(request(), {**beta_wrote(), "unavailable": ["refusal_audit"]}, policy(), "p-1")
        self.assertEqual((out["result"]["allowed"], out["audit_written"], out["permit"]), (False, False, None))
        self.assertEqual(out["result"]["codes"], ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])

    def test_early_refusal_record_before_any_source_is_read(self):
        req = request(purpose="probe")
        result = gate.evaluate(req, {}, policy())
        refusal = gate.refusal_record(req, result, "2026-01-02T00:00:00+00:00", "early")
        self.assertEqual((refusal["code"], refusal["linked_ids"], refusal["lock_before"]),
                         ("PROBE-PURPOSE-CONFLICT", None, None))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        out = gate.issue_permit(request(run_id="run-1", model="alpha-code"), {}, policy(), "p-1")
        self.permit, digest = out["permit"], out["permit_sha256"]
        self.row = {"run_id": "run-1", "work_id": "W-A", "engine": "engine-alpha", "role": "code",
                    "author_launch_policy": "author-launch/v2", "launch_permit_id": "p-1",
                    "launch_permit_sha256": digest, "actual_engine_families": ["engine-alpha"]}

    def evidence(self, row=None, rows=None, records=None, **options):
        row = self.row if row is None else row
        return gate.permit_evidence(row, [row] if rows is None else rows,
                                    [self.permit] if records is None else records, **options)

    def test_verified_and_each_failure(self):
        void = void_line("p-1", run_id="run-1")
        cases = [(dict(self.row, launch_permit_sha256="0" * 64), None, None, "launch permit digest mismatch"),
                 (dict(self.row, engine="engine-beta", actual_engine_families=["engine-beta"]), None, None,
                  "launch permit identity mismatch"),
                 (dict(self.row, run_id="run-2"), None, None, "launch permit run mismatch"),
                 (None, None, [self.permit, void], "launch permit voided but the run is recorded"),
                 (dict(self.row, actual_engine_families=["engine-alpha", "engine-beta"]), None, None,
                  "actual engine families differ from the launch permit"),
                 (None, [self.row, dict(self.row, run_id="run-2")], None, "launch permit named by several runs")]
        # A caller that knows the policy's families passes them; the verdicts stay the same.
        for options in ({}, {"families": FAMILIES}):
            self.assertEqual(self.evidence(**options), ("verified", []))
            for row, rows, records, error in cases:
                with self.subTest(error=error, families="families" in options):
                    status, errors = self.evidence(row, rows, records, **options)
                    self.assertEqual(status, "invalid")
                    self.assertIn(error, errors)

    def test_missing_unique_legacy_and_isolated_outer_run(self):
        self.assertEqual(self.evidence(records=[])[0], "missing")
        self.assertEqual(self.evidence(dict(self.row, launch_permit_id=None))[0], "missing")
        self.assertEqual(self.evidence(records=[self.permit, dict(self.permit)])[0], "invalid")
        self.assertEqual(self.evidence(records=["broken"])[0], "invalid")
        legacy = {key: value for key, value in self.row.items() if key != "author_launch_policy"}
        self.assertEqual(self.evidence(legacy), ("legacy", []))
        self.assertEqual(self.evidence(legacy, require=True)[0], "legacy")
        self.assertTrue(self.evidence(legacy, require=True)[1])
        inner = dict(self.row, run_id="run-inner")
        self.assertEqual(self.evidence(inner)[0], "invalid")
        self.assertEqual(self.evidence(inner, outer_run_id="run-1"), ("verified", []))

    def test_a_void_only_cancels_the_permit_listed_before_it(self):
        void = void_line("p-1", run_id="run-1")
        self.assertEqual(self.evidence(records=[void, self.permit]), ("verified", []))
        status, errors = self.evidence(records=[self.permit, void])
        self.assertEqual(status, "invalid")
        self.assertIn("launch permit voided but the run is recorded", errors)

    def test_unrelated_ledger_lines_leave_the_verdict_alone(self):
        other = dict(self.permit, permit_id="p-9", run_id="run-9", work_id="W-C")
        records = [other, self.permit, void_line("p-9", "W-C"), dict(other)]
        self.assertEqual(self.evidence(records=records), ("verified", []))
        # A second copy of this run's own permit never verifies, wherever a void sits.
        for records in ([self.permit, void_line("p-1"), dict(self.permit)],
                        [void_line("p-1"), self.permit, dict(self.permit)]):
            with self.subTest(records=[line["type"] for line in records]):
                self.assertEqual(self.evidence(records=records)[0], "invalid")


class RunIdentityTests(unittest.TestCase):
    """A v2 permit and its delivery name a usable run (contract sections 3, 8 and 10): no run id, no permit, and two
    missing run ids never match; an isolated entry's verified outer run still does. The early check runs before a
    run id is assigned. Missing means left out, null or empty (NO_RUN_ID)."""

    def test_the_early_check_runs_before_a_run_id_is_assigned(self):
        for label, req, snapshot in admitted_launches():
            for missing in NO_RUN_ID:
                with self.subTest(launch=label, missing=missing):
                    result = gate.evaluate(without_run_id(req, **missing), snapshot, policy())
                    self.assertEqual((result["allowed"], result["codes"]), (True, []))

    def test_no_permit_without_a_usable_run_id(self):
        for label, req, snapshot in admitted_launches():
            with self.subTest(launch=label, run_id="run-9"):
                out = gate.issue_permit({**req, "run_id": "run-9"}, snapshot, policy(), "p-9")
                self.assertIsNone(out["refusal"], out["result"]["codes"])
                self.assertEqual(out["permit"]["run_id"], "run-9")
            for missing in NO_RUN_ID:
                with self.subTest(launch=label, missing=missing):
                    out = gate.issue_permit(without_run_id(req, **missing), snapshot, policy(), "p-9")
                    result = out["result"]
                    self.assertEqual((out["permit"], out["permit_sha256"]), (None, None))
                    self.assertEqual((result["allowed"], result["codes"], result["missing_approval"],
                                      result["affects_lock"], result["exception_id"]),
                                     (False, ["AUTHOR-LAUNCH-DENIED"], None, False, None))
                    self.assertNotEqual(result["reason"], "unexpected")
                    self.assertEqual(out["refusal"]["codes"], ["AUTHOR-LAUNCH-DENIED"])

    def test_two_missing_run_ids_never_match(self):
        out = gate.issue_permit(writer("engine-alpha"), {}, policy(), "p-1")
        for on_permit in NO_RUN_ID:
            # A permit line that names no run, as one issued before run ids were required would.
            permit = without_run_id(out["permit"], **on_permit)
            for on_row in NO_RUN_ID:
                row = without_run_id(run_row(out), launch_permit_sha256=canonical_sha256(permit), **on_row)
                for outer in (None, ""):
                    with self.subTest(permit=on_permit, row=on_row, outer_run_id=outer):
                        status, errors = gate.permit_evidence(row, [row], [permit], outer_run_id=outer)
                        self.assertEqual(status, "invalid")
                        self.assertTrue(errors)

    def test_a_named_run_or_a_verified_outer_run_still_verifies(self):
        out = gate.issue_permit(writer("engine-alpha", run_id="run-outer"), {}, policy(), "p-1")
        permit, row = out["permit"], run_row(out)
        self.assertEqual(gate.permit_evidence(row, [row], [permit]), ("verified", []))
        inner = dict(row, run_id="run-inner")
        self.assertEqual(gate.permit_evidence(inner, [inner], [permit], outer_run_id="run-outer"), ("verified", []))
        for outer in (None, "", "run-inner", "run-other"):
            with self.subTest(outer_run_id=outer):
                self.assertEqual(gate.permit_evidence(inner, [inner], [permit], outer_run_id=outer)[0], "invalid")
        # An outer run cannot stand behind a permit that names no run.
        for missing in NO_RUN_ID:
            bare = without_run_id(permit, **missing)
            claimed = dict(inner, launch_permit_sha256=canonical_sha256(bare))
            with self.subTest(permit=missing):
                self.assertEqual(gate.permit_evidence(claimed, [claimed], [bare], outer_run_id="run-outer")[0],
                                 "invalid")

    def test_legacy_and_missing_verdicts_do_not_depend_on_a_run_id(self):
        out = gate.issue_permit(writer("engine-alpha"), {}, policy(), "p-1")
        row = without_run_id(run_row(out))
        for label, legacy in (("no policy", {k: v for k, v in row.items() if k != "author_launch_policy"}),
                              ("older policy", dict(row, author_launch_policy="author-launch/v1"))):
            with self.subTest(row=label):
                self.assertEqual(gate.permit_evidence(legacy, [legacy], [out["permit"]]), ("legacy", []))
                status, errors = gate.permit_evidence(legacy, [legacy], [out["permit"]], require=True)
                self.assertEqual(status, "legacy")
                self.assertTrue(errors)
        unnamed = dict(row, launch_permit_id=None)
        self.assertEqual(gate.permit_evidence(unnamed, [unnamed], [out["permit"]])[0], "missing")
        self.assertEqual(gate.permit_evidence(row, [row], [])[0], "missing")


class PermitIdTests(unittest.TestCase):
    """The proposed permit id is checked before the authoritative permit is issued (contract sections 4 step 12 and
    8): the ledger keeps one line per id, so an id already in it (a void or a damaged line included), or one no
    ledger line could carry, issues nothing. The documented diagnostic is exactly AUTHOR-PERMIT-WRITE with reason
    permit-id (README), and the check runs only once the decision itself admits."""

    REFUSED = ("AUTHOR-PERMIT-WRITE", ["AUTHOR-PERMIT-WRITE"], "permit-id", None, False)

    def assertNotIssued(self, req, snapshot, permit_id):
        out = gate.issue_permit(req, snapshot, policy(), permit_id)
        result = out["result"]
        self.assertEqual((out["permit"], out["permit_sha256"], result["allowed"]), (None, None, False))
        self.assertEqual((result["code"], result["codes"], result["reason"], result["missing_approval"],
                          result["affects_lock"]), self.REFUSED)
        self.assertEqual((out["refusal"]["code"], out["refusal"]["codes"]), ("AUTHOR-PERMIT-WRITE", result["codes"]))

    def test_an_id_already_in_the_ledger_is_never_issued_again(self):
        review = permit_line("p-r", family="engine-alpha", role="review")
        legacy = dict(permit_line("p-0"), policy="author-launch/v1")
        cases = [("same task", {"permits": [permit_line("p-1", family="engine-alpha")]}, writer("engine-alpha"), "p-1"),
                 ("voided", {"permits": [permit_line("p-1", run_id="run-0"), void_line("p-1", run_id="run-0")]},
                  writer("engine-alpha"), "p-1"),
                 ("unrelated task", {"permits": [permit_line("p-9", "W-C")]}, writer("engine-alpha"), "p-9"),
                 ("review permit", {**beta_wrote(high=False), "permits": [review]}, writer("engine-beta"), "p-r"),
                 ("older permit", {"permits": [legacy]}, writer("engine-beta"), "p-0"),
                 ("only a void", {"permits": [void_line("p-9", "W-C")]}, writer("engine-alpha"), "p-9"),
                 ("damaged line, unrelated task", {"permits": [{"type": "permit", "permit_id": "p-9", "work_id": "W-C"}]},
                  writer("engine-alpha"), "p-9"),
                 ("damaged line, unreadable task", {"permits": [{"type": "permit", "permit_id": "p-9", "work_id": None}]},
                  writer("engine-alpha"), "p-9"),
                 ("incomplete void, unrelated task",
                  {"permits": [{"type": "void", "permit_id": "p-9", "work_id": "W-C", "reason": "never_started"}]},
                  writer("engine-alpha"), "p-9")]
        for label, snapshot, req, taken in cases:
            with self.subTest(case=label):
                # Control: under a fresh id the same launch is admitted, so only the id is refused.
                self.assertIsNotNone(gate.issue_permit(req, snapshot, policy(), "p-fresh")["permit"])
                self.assertNotIssued(req, snapshot, taken)

    def test_a_refused_write_and_a_refused_id_read_differently(self):
        # The ledger being unwritable is the same code without the permit-id reason.
        out = gate.issue_permit(writer("engine-alpha"), {"unavailable": ["permit_write"]}, policy(), "p-1")
        self.assertIsNone(out["permit"])
        self.assertEqual((out["result"]["codes"], out["result"]["reason"]), (["AUTHOR-PERMIT-WRITE"], None))

    def test_the_id_is_checked_only_after_the_decision_admits(self):
        # A refused launch keeps its own codes; a taken id adds nothing to them.
        snapshot = {"permits": [permit_line("p-1")]}
        out = gate.issue_permit(writer("engine-alpha"), snapshot, policy(), "p-1")
        self.assertIsNone(out["permit"])
        self.assertEqual((out["result"]["codes"], out["refusal"]["codes"]),
                         (["AUTHOR-LOCK-MISMATCH"], ["AUTHOR-LOCK-MISMATCH"]))
        # A missing run id is checked before the id, so it stays the main code.
        out = gate.issue_permit(without_run_id(writer("engine-alpha")), {}, policy(), "bad id")
        self.assertIsNone(out["permit"])
        self.assertEqual((out["result"]["code"], out["result"]["reason"]), ("AUTHOR-LAUNCH-DENIED", "run-id"))

    def test_an_exception_launch_under_a_taken_id_writes_no_consuming_permit(self):
        snapshot = {**sequence(EXCEPTION_SEQUENCE)["snapshot"], "permits": [permit_line("p-taken", "W-C")]}
        req = writer("engine-alpha", exception_id="EXC-W-A-1", now="2026-01-02T00:00:00+00:00",
                     input_sha256=approval("EXC-W-A-1")["input_sha256"])
        self.assertNotIssued(req, snapshot, "p-taken")
        out = gate.issue_permit(req, snapshot, policy(), "p-fresh")
        self.assertIsNone(out["refusal"], out["result"]["codes"])
        self.assertEqual(out["permit"]["exception_id"], "EXC-W-A-1")

    def test_a_malformed_id_is_refused_without_raising(self):
        for permit_id in (None, "", "bad id", "p#1", "x" * 129, 7):
            with self.subTest(permit_id=permit_id):
                self.assertNotIssued(writer("engine-alpha"), {}, permit_id)

    def test_a_fresh_id_appends_without_corrupting_the_ledger(self):
        ledger = [permit_line("p-1", family="engine-alpha")]
        out = gate.issue_permit(writer("engine-alpha", run_id="run-2"), {"permits": ledger}, policy(), "p-2")
        self.assertIsNone(out["refusal"], out["result"]["codes"])
        self.assertEqual(out["permit"]["permit_id"], "p-2")
        ledger = ledger + [out["permit"]]
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                after = gate.evaluate(writer("engine-alpha", run_id="run-3"), {"permits": ledger}, policy(), stage)
                self.assertEqual((after["allowed"], after["codes"], after["warnings"]), (True, [], []))
        row = run_row(out)
        self.assertEqual(gate.permit_evidence(row, [row], ledger), ("verified", []))


class ConsumptionMarkerTests(unittest.TestCase):
    """A permit line naming an approval consumes it (contract sections 3 and 7), also when the line's task cannot be
    read: that approval is refused. For everything else the damaged line stays bad history outside the linked set."""

    DAMAGED = ({}, {"work_id": None}, {"work_id": ""}, {"work_id": "W A"}, {"work_id": ["W-A"]})
    CONSUMED = ["AUTHOR-EXCEPTION-CONSUMED", "AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"]

    def snapshot(self, *lines, approvals=()):
        """The exception sequence's state with a valid permit of its existing author, then LINES, in the ledger."""
        base = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        document = {**base["exceptions"], "approvals": base["exceptions"]["approvals"] + list(approvals)}
        return {**base, "exceptions": document, "permits": [permit_line("p-b"), *lines]}

    def marker(self, approval_id="EXC-W-A-1", **task):
        """A permit line that used APPROVAL_ID, attributed to TASK (empty: no work_id at all)."""
        return {"type": "permit", "permit_id": "p-old", "family": "engine-alpha", "role": "code",
                "exception_id": approval_id, **task}

    def launch(self, approval_id=None):
        if approval_id is None:
            return writer("engine-alpha")
        return writer("engine-alpha", exception_id=approval_id, now="2026-01-02T00:00:00+00:00",
                      input_sha256=approval("EXC-W-A-1")["input_sha256"])

    def test_a_marker_whose_task_is_damaged_still_consumes_its_approval(self):
        for task in self.DAMAGED:
            snapshot = self.snapshot(self.marker(**task))
            for stage in ("early", "permit"):
                with self.subTest(task=task, stage=stage):
                    result = gate.evaluate(self.launch("EXC-W-A-1"), snapshot, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["exception_id"]),
                                     (False, self.CONSUMED, None))
            with self.subTest(task=task, stage="issue"):
                out = gate.issue_permit(self.launch("EXC-W-A-1"), snapshot, policy(), "p-exception")
                self.assertIsNone(out["permit"])
                self.assertEqual(out["refusal"]["codes"], self.CONSUMED)

    def test_an_intact_marker_of_another_task_consumes_it_alike(self):
        # The reference point for the damaged lines: a marker on any task is a use of the approval.
        snapshot = self.snapshot(self.marker(work_id="W-C"))
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(self.launch("EXC-W-A-1"), snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"]), (False, self.CONSUMED))

    def test_other_approvals_and_launches_read_past_the_damaged_marker(self):
        second = {**approval("EXC-W-A-1"), "approval_id": "EXC-W-A-2", "approval_source": "fictitious approval record 8"}
        keys = ("allowed", "codes", "risk", "linked_ids", "authors_before", "lock_before")
        clean = {stage: gate.evaluate(self.launch(), self.snapshot(), policy(), stage) for stage in ("early", "permit")}
        for task in self.DAMAGED:
            # Another approval, and a damaged line that names no approval, leave the exception usable.
            for line, approval_id in ((self.marker(**task), "EXC-W-A-2"), (self.marker(None, **task), "EXC-W-A-1")):
                with self.subTest(task=task, marker=line["exception_id"], launch=approval_id):
                    out = gate.issue_permit(self.launch(approval_id), self.snapshot(line, approvals=[second]), policy(),
                                            "p-exception")
                    self.assertIsNone(out["refusal"], out["result"]["codes"])
                    self.assertEqual((out["permit"]["exception_id"], out["permit"]["authors_before"]),
                                     (approval_id, ["engine-beta"]))
            # A launch without an exception counts the valid lines alone and warns about the damaged one.
            for stage, reference in clean.items():
                with self.subTest(task=task, stage=stage):
                    result = gate.evaluate(self.launch(), self.snapshot(self.marker(**task)), policy(), stage)
                    self.assertEqual({k: result[k] for k in keys}, {k: reference[k] for k in keys})
                    self.assertTrue(result["warnings"])


class DeliveryVoidTests(unittest.TestCase):
    """Delivery reads voids by the launch's rules (contract sections 4 step 5, 8 and 10): only a well-formed void of
    the permit's own task, listed after it, cancels the permit. A void of another task after it is an id collision
    and a malformed one a corrupt line; neither is a void. Every ledger here is judged both ways."""

    VOIDED = "launch permit voided but the run is recorded"

    def test_delivery_reads_the_same_voids_as_launch(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        permit, row = out["permit"], run_row(out)
        counted, cancelled, corrupt = ["AUTHOR-LOCK-MISMATCH"], [], ["AUTHOR-PERMIT-FORMAT"]
        # Every void names the permit's own run, so each case changes one thing (VoidAttributionTests: other runs).
        void = void_line("p-1", run_id="run-b")
        cases = [("permit alone", [permit], counted, "verified"),
                 ("void after", [permit, void], cancelled, "voided"),
                 ("void before", [void, permit], counted, "verified"),
                 ("void of another id after", [permit, dict(void, permit_id="p-2")], counted, "verified"),
                 ("other task's void before", [dict(void, work_id="W-C"), permit], counted, "verified"),
                 ("other task's void after", [permit, dict(void, work_id="W-C")], corrupt, "invalid"),
                 ("malformed void after", [permit, dict(void, reason="crashed")], corrupt, "invalid"),
                 ("other task's malformed void after", [permit, dict(void, work_id="W-C", reason="crashed")],
                  counted, "verified")]
        for label, ledger, codes, verdict in cases:
            with self.subTest(case=label):
                # Launch: the next writer of another family sees the permit as an author, as cancelled, or as corrupt.
                self.assertEqual(gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy())["codes"], codes)
                status, errors = gate.permit_evidence(row, [row], ledger)
                if verdict == "verified":
                    self.assertEqual((status, errors), ("verified", []))
                else:
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)
                    self.assertEqual(self.VOIDED in errors, verdict == "voided", errors)


class VoidRecordTests(unittest.TestCase):
    """A persisted void is a complete record (contract section 8): type, permit_id, run_id, work_id, reason, entry and
    voided_at. One whose run_id, entry or voided_at is left out, empty or not a value of that field is a damaged line
    that cancels nothing: refused on its own task at launch and failed at delivery, wherever it sits; for an unrelated
    task it is bad history that is only warned about and skipped."""

    VOIDED = DeliveryVoidTests.VOIDED
    DAMAGED = [(field, change) for field in ("run_id", "entry", "voided_at") for change in ("left out", None, "", 7)]
    DAMAGED += [("run_id", "bad id"), ("voided_at", "2026-01-02T00:00:00")]

    def setUp(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        self.permit, self.row = out["permit"], run_row(out)

    def damaged(self, permit_id, work_id, field, change):
        line = void_line(permit_id, work_id, run_id="run-b")
        return without(line, field) if change == "left out" else {**line, field: change}

    def test_a_complete_void_cancels_the_permit_before_it(self):
        # Its time may carry any offset, or Z for UTC, on every supported Python (3.10 included).
        for voided_at in (VOIDED_AT, "2026-01-02T00:00:00Z", "2026-01-01T19:00:00-05:00"):
            void = void_line("p-1", run_id="run-b", voided_at=voided_at)
            for label, ledger in (("issued permit", [self.permit, void]),
                                  ("older permit line", [permit_line("p-1", run_id="run-b"), void])):
                for stage in ("early", "permit"):
                    with self.subTest(voided_at=voided_at, permit=label, stage=stage):
                        result = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy(), stage)
                        self.assertEqual((result["allowed"], result["codes"], result["authors_before"],
                                          result["lock_before"], result["warnings"]),
                                         (True, [], [], {"state": "none", "family": None}, []))
            with self.subTest(voided_at=voided_at, stage="delivery"):
                status, errors = gate.permit_evidence(self.row, [self.row], [self.permit, void])
                self.assertEqual(status, "invalid")
                self.assertIn(self.VOIDED, errors)

    def test_an_incomplete_void_on_its_task_is_damaged_wherever_it_sits(self):
        for field, change in self.DAMAGED:
            for place in ("after", "before"):
                line = self.damaged("p-1", "W-A", field, change)
                ledger = [self.permit, line] if place == "after" else [line, self.permit]
                with self.subTest(field=field, change=change, place=place):
                    for req in (writer("engine-alpha"), writer("engine-beta")):
                        for stage in ("early", "permit"):
                            result = gate.evaluate(req, {"permits": ledger}, policy(), stage)
                            self.assertEqual((result["allowed"], result["codes"], result["missing_approval"]),
                                             (False, ["AUTHOR-PERMIT-FORMAT"], None))
                        out = gate.issue_permit(req, {"permits": ledger}, policy(), "p-new")
                        self.assertEqual((out["permit"], out["refusal"]["codes"]), (None, ["AUTHOR-PERMIT-FORMAT"]))
                    status, errors = gate.permit_evidence(self.row, [self.row], ledger)
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)
                    self.assertNotIn(self.VOIDED, errors)

    def test_an_incomplete_void_of_an_unrelated_task_only_warns(self):
        for field, change in self.DAMAGED:
            unrelated = [permit_line("p-9", "W-C"), self.damaged("p-9", "W-C", field, change)]
            ledger = [self.permit] + unrelated
            with self.subTest(field=field, change=change):
                for stage in ("early", "permit"):
                    result = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"]),
                                     (False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"]))
                    self.assertTrue(result["warnings"])
                self.assertEqual(gate.permit_evidence(self.row, [self.row], ledger), ("verified", []))
                # The task it names reads it as damaged, not as having cancelled that task's permit.
                result = gate.evaluate(writer("engine-alpha", "W-C"), {"permits": unrelated}, policy())
                self.assertEqual((result["allowed"], result["codes"]), (False, ["AUTHOR-PERMIT-FORMAT"]))


class VoidAttributionTests(unittest.TestCase):
    """A void releases only the run its permit was issued for (contract sections 5 and 8): a complete void after the
    permit, of its task, naming the run the permit names. A void naming another run releases nothing, and no void
    releases a permit line that names no run (one from before run ids were required): no run identity is guessed.
    Such a void is neither an id collision nor a damaged line, so launch keeps counting the permit as author and lock
    and decides exactly as without the void; a delivery facing such a void fails closed."""

    VOIDED = DeliveryVoidTests.VOIDED

    def setUp(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        self.permit, self.row = out["permit"], run_row(out)

    def assertNotReleased(self, req, snapshot, codes, reason=None, authors=("engine-beta",)):
        """REQ decides on SNAPSHOT exactly by CODES and REASON (admitted when CODES is empty), with exactly AUTHORS
        counted, the unreleased permit's family among them."""
        for stage in ("early", "permit"):
            with self.subTest(stage=stage):
                result = gate.evaluate(req, snapshot, policy(), stage)
                self.assertEqual((result["allowed"], result["codes"], result["reason"], result["authors_before"]),
                                 (not codes, codes, reason, sorted(authors)))

    def test_a_void_releases_only_the_run_it_names(self):
        released = [self.permit, void_line("p-1", run_id="run-b")]
        for stage in ("early", "permit"):
            with self.subTest(void_run="run-b", stage=stage):
                result = gate.evaluate(writer("engine-alpha"), {"permits": released}, policy(), stage)
                self.assertEqual((result["allowed"], result["authors_before"], result["lock_before"]),
                                 (True, [], {"state": "none", "family": None}))
        status, errors = gate.permit_evidence(self.row, [self.row], released)
        self.assertEqual(status, "invalid")
        self.assertIn(self.VOIDED, errors)
        for run in ("run-a", "run-void"):
            ledger = [self.permit, void_line("p-1", run_id=run)]
            with self.subTest(void_run=run):
                self.assertNotReleased(writer("engine-alpha"), {"permits": ledger}, ["AUTHOR-LOCK-MISMATCH"])
                self.assertNotReleased(writer("engine-alpha"), {"registry": {"high_risk": ["W-A"]}, "permits": ledger},
                                       ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
                # The run is recorded under this permit while a void of it names another run: never verified.
                status, errors = gate.permit_evidence(self.row, [self.row], ledger)
                self.assertEqual(status, "invalid")
                self.assertTrue(errors)

    def test_an_isolated_entry_is_released_only_by_a_void_of_its_outer_run(self):
        # The permit names the outer run the host signed for; the delivery checks the inner run against it.
        out = gate.issue_permit(writer("engine-beta", run_id="run-outer"), {}, policy(), "p-1")
        permit, inner = out["permit"], dict(run_row(out), run_id="run-inner")
        outer, other = [permit, void_line("p-1", run_id="run-outer")], [permit, void_line("p-1", run_id="run-inner")]
        result = gate.evaluate(writer("engine-alpha"), {"permits": outer}, policy())
        self.assertEqual((result["allowed"], result["authors_before"]), (True, []))
        self.assertNotReleased(writer("engine-alpha"), {"permits": other}, ["AUTHOR-LOCK-MISMATCH"])
        self.assertEqual(gate.permit_evidence(inner, [inner], [permit], outer_run_id="run-outer"), ("verified", []))
        status, errors = gate.permit_evidence(inner, [inner], outer, outer_run_id="run-outer")
        self.assertEqual(status, "invalid")
        self.assertIn(self.VOIDED, errors)
        self.assertEqual(gate.permit_evidence(inner, [inner], other, outer_run_id="run-outer")[0], "invalid")

    def test_a_permit_line_naming_no_run_is_never_released(self):
        # Whatever run id a void states, for such a line it is a guess; the line stays author, lock and evidence.
        locked = {"state": "locked", "family": "engine-beta"}
        for missing in NO_RUN_ID:
            line = permit_line("p-0", **missing)
            for run in ("run-0", "run-void", "p-0"):
                ledger = [line, void_line("p-0", run_id=run)]
                for stage in ("early", "permit"):
                    with self.subTest(permit=missing, void_run=run, stage=stage):
                        result = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy(), stage)
                        self.assertEqual((result["allowed"], result["codes"], result["authors_before"], result["lock_before"]),
                                         (False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], locked))
                        result = gate.evaluate(writer("engine-alpha"), {"registry": {"high_risk": ["W-A"]},
                                                                        "permits": ledger}, policy(), stage)
                        self.assertEqual(result["codes"], ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
                        result = gate.evaluate(writer("engine-beta"), {"permits": ledger}, policy(), stage)
                        self.assertEqual((result["allowed"], result["authors_before"]), (True, ["engine-beta"]))
            # Nor do two missing run ids match: a void naming no run is a damaged line on its task.
            for absent in NO_RUN_ID:
                with self.subTest(permit=missing, void_run=absent):
                    ledger = [line, without_run_id(void_line("p-0"), **absent)]
                    self.assertEqual(gate.evaluate(writer("engine-beta"), {"permits": ledger}, policy())["codes"],
                                     ["AUTHOR-PERMIT-FORMAT"])

    def test_only_the_original_writer_resumes_whatever_run_a_void_names(self):
        # High risk, engine-alpha registered as the original writer; engine-beta's only trace is its permit for run-b.
        beta = permit_line("p-b", run_id="run-b")
        snapshot = {"registry": {"high_risk": ["W-A"], "writer_locks": {"W-A": "engine-alpha"}},
                    "runs": [{"work_id": "W-A", "engine": "engine-alpha", "role": "code"}], "permits": [beta]}
        out = gate.issue_permit(writer("engine-alpha", run_id="run-a"), snapshot, policy(), "p-a")
        self.assertIsNotNone(out["permit"], out["result"]["codes"])
        row = run_row(out)
        rows, ledger = snapshot["runs"] + [row], [beta, out["permit"]]
        # Control: a void of engine-beta's own run proves it never started, so engine-beta is no author and may review.
        released = {**snapshot, "runs": rows, "permits": ledger + [void_line("p-b", run_id="run-b")]}
        result = gate.evaluate(reviewer("engine-beta", "high"), released, policy(), "permit")
        self.assertEqual((result["allowed"], result["authors_before"]), (True, ["engine-alpha"]))
        both = ("engine-alpha", "engine-beta")
        for run in ("run-a", "run-x"):
            state = {**snapshot, "runs": rows, "permits": ledger + [void_line("p-b", run_id=run)]}
            with self.subTest(void_run=run):
                self.assertNotReleased(writer("engine-alpha"), state, [], authors=both)
                self.assertNotReleased(writer("engine-beta"), state,
                                       ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-DUAL-EXISTING"], authors=both)
                for engine, reason in (("engine-beta", "review-author"), ("engine-gamma", "review-high-risk-family")):
                    self.assertNotReleased(reviewer(engine, "high"), state, ["AUTHOR-LAUNCH-DENIED"], reason, both)
                self.assertEqual(gate.permit_evidence(row, rows, state["permits"]), ("verified", []))
        # The resumed run's own permit: a void of run-a voids it; a void of it naming another run fails closed too.
        status, errors = gate.permit_evidence(row, rows, ledger + [void_line("p-a", run_id="run-a")])
        self.assertEqual(status, "invalid")
        self.assertIn(self.VOIDED, errors)
        self.assertEqual(gate.permit_evidence(row, rows, ledger + [void_line("p-a", run_id="run-b")])[0], "invalid")


class DeliveryAttributionTests(unittest.TestCase):
    """Delivery attributes a damaged line to the task it names before asking whether the permit is unique (contract
    section 10), as launch does (section 4 step 5): a damaged line of another task is skipped, one of the permit's own
    task or of no readable task fails the delivery. Well-formed lines keep their ids unique across the whole ledger."""

    def setUp(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        self.permit, self.row = out["permit"], run_row(out)

    def damaged_lines(self, **task):
        """Lines naming this permit's id that launch reads neither as a permit nor as a void, attributed to TASK."""
        void = without(void_line("p-1", run_id="run-b"), "work_id")
        return [("permit without a family", {"type": "permit", "permit_id": "p-1", "role": "code", "exception_id": None,
                                             **task}),
                ("permit with an odd family", {"type": "permit", "permit_id": "p-1", "family": ["engine-beta"],
                                               "role": "code", "exception_id": None, **task}),
                ("void with another reason", {**void, "reason": "crashed", **task}),
                ("void without voided_at", {**without(void, "voided_at"), **task})]

    def ledgers(self, line):
        return (("after", [self.permit, line]), ("before", [line, self.permit]))

    # Old callers, and callers passing the families they know (DeliveryFamiliesTests): attribution is the same.
    OPTIONS = ({}, {"families": FAMILIES})

    def test_a_damaged_line_of_another_task_is_skipped_before_uniqueness(self):
        lines = self.damaged_lines(work_id="W-C")
        for label, line in lines:
            for place, ledger in self.ledgers(line):
                with self.subTest(line=label, place=place):
                    for options in self.OPTIONS:
                        self.assertEqual(gate.permit_evidence(self.row, [self.row], ledger, **options), ("verified", []))
                    # Launch reads the same ledger: the permit counts, the damaged line is warned about and skipped.
                    result = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy())
                    self.assertEqual((result["codes"], result["authors_before"]), (["AUTHOR-LOCK-MISMATCH"], ["engine-beta"]))
                    self.assertTrue(result["warnings"])
        everything = [line for _, line in lines]
        self.assertEqual(gate.permit_evidence(self.row, [self.row], everything[:2] + [self.permit] + everything[2:]),
                         ("verified", []))

    def test_a_damaged_line_of_the_permit_task_or_no_readable_task_fails(self):
        # Unhashable task values included: attribution by membership must not raise on them.
        for task in ({"work_id": "W-A"}, {}, {"work_id": None}, {"work_id": ""}, {"work_id": "W A"}, {"work_id": ["W-A"]},
                     {"work_id": {"W-A": "W-A"}}):
            for label, line in self.damaged_lines(**task):
                for place, ledger in self.ledgers(line):
                    for options in self.OPTIONS:
                        with self.subTest(task=task, line=label, place=place, families="families" in options):
                            status, errors = gate.permit_evidence(self.row, [self.row], ledger, **options)
                            self.assertEqual(status, "invalid")
                            self.assertTrue(errors)
                            self.assertNotIn(DeliveryVoidTests.VOIDED, errors)
        for label, line in self.damaged_lines(work_id="W-A"):
            with self.subTest(launch=label):
                self.assertEqual(gate.evaluate(writer("engine-beta"), {"permits": [self.permit, line]}, policy())["codes"],
                                 ["AUTHOR-PERMIT-FORMAT"])

    def test_well_formed_ids_stay_unique_across_the_ledger(self):
        issued = gate.issue_permit(writer("engine-alpha", "W-C", run_id="run-c"), {}, policy(), "p-1")["permit"]
        for label, line in (("older permit line of another task", permit_line("p-1", "W-C", "engine-alpha")),
                            ("issued permit of another task", issued),
                            ("second copy", dict(self.permit))):
            for place, ledger in self.ledgers(line):
                with self.subTest(line=label, place=place):
                    status, errors = gate.permit_evidence(self.row, [self.row], ledger)
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)
                    self.assertEqual(gate.evaluate(writer("engine-beta"), {"permits": ledger}, policy())["codes"],
                                     ["AUTHOR-PERMIT-FORMAT"])
        # Another task's well-formed permit under its own id leaves the verdict alone.
        other = dict(issued, permit_id="p-2")
        self.assertEqual(gate.permit_evidence(self.row, [self.row], [other, self.permit]), ("verified", []))


class DeliveryFamiliesTests(unittest.TestCase):
    """The delivery check reads no managed policy, so a caller that knows the policy's families may pass them as the
    optional keyword families. Given them, each line with the permit's id is read as launch reads it under that
    policy: a permit line of a family outside them is a damaged line, attributed to its task like any other. Old
    callers, passing none, keep the conservative reading: any usable family name is a well-formed permit line, and
    well-formed lines keep their id unique across the ledger."""

    def setUp(self):
        self.assertEqual(FAMILIES, policy()["families"])
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        self.permit, self.row = out["permit"], run_row(out)

    def evidence(self, ledger, row=None, **options):
        row = self.row if row is None else row
        return gate.permit_evidence(row, [row], ledger, **options)

    def test_an_unknown_family_of_another_task_is_skipped_only_when_families_are_known(self):
        foreign = permit_line("p-1", "W-C", family="engine-delta", run_id="run-c")
        for place, ledger in (("after", [self.permit, foreign]), ("before", [foreign, self.permit])):
            with self.subTest(place=place):
                status, errors = self.evidence(ledger)
                self.assertEqual(status, "invalid")
                self.assertTrue(errors)
                self.assertEqual(self.evidence(ledger, families=FAMILIES), ("verified", []))
                # Launch reads the line alike: bad history of another task, warned about and skipped.
                result = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, policy())
                self.assertEqual((result["codes"], result["authors_before"]), (["AUTHOR-LOCK-MISMATCH"], ["engine-beta"]))
                self.assertTrue(result["warnings"])
        # The keyword combines with the existing ones.
        inner = dict(self.row, run_id="run-inner")
        self.assertEqual(gate.permit_evidence(inner, [inner], [self.permit, foreign], require=True, outer_run_id="run-b",
                                              families=FAMILIES), ("verified", []))

    def test_an_unknown_family_of_the_permit_task_or_no_readable_task_fails_either_way(self):
        for task in ({"work_id": "W-A"}, {"work_id": None}, {"work_id": {"W-A": "W-A"}}):
            line = {**permit_line("p-1", family="engine-delta"), **task}
            for place, ledger in (("after", [self.permit, line]), ("before", [line, self.permit])):
                for options in ({}, {"families": FAMILIES}):
                    with self.subTest(task=task, place=place, families="families" in options):
                        status, errors = self.evidence(ledger, **options)
                        self.assertEqual(status, "invalid")
                        self.assertTrue(errors)
        line = permit_line("p-1", family="engine-delta")
        self.assertEqual(gate.evaluate(writer("engine-beta"), {"permits": [self.permit, line]}, policy())["codes"],
                         ["AUTHOR-PERMIT-FORMAT"])

    def test_the_permit_itself_must_be_of_a_known_family(self):
        wider = policy(families=FAMILIES + ["engine-delta"])
        out = gate.issue_permit(writer("engine-delta", run_id="run-d"), {}, wider, "p-d")
        self.assertIsNotNone(out["permit"], out["result"]["codes"])
        permit, row = out["permit"], run_row(out)
        self.assertEqual(gate.permit_evidence(row, [row], [permit]), ("verified", []))
        self.assertEqual(gate.permit_evidence(row, [row], [permit], families=wider["families"]), ("verified", []))
        status, errors = gate.permit_evidence(row, [row], [permit], families=FAMILIES)
        self.assertEqual(status, "invalid")
        self.assertTrue(errors)
        # Launch under the narrower policy reads that line as damaged on its task.
        self.assertEqual(gate.evaluate(writer("engine-alpha"), {"permits": [permit]}, policy())["codes"],
                         ["AUTHOR-PERMIT-FORMAT"])

    def test_odd_values_fail_closed_without_raising(self):
        for family in (["engine-beta"], {"engine-beta": "engine-beta"}):
            line = permit_line("p-1", "W-C", family=family)
            for options in ({}, {"families": FAMILIES}):
                with self.subTest(family=family, families="families" in options):
                    self.assertEqual(self.evidence([self.permit, line], **options), ("verified", []))
                    unreadable = {**line, "work_id": {"W-C": "W-C"}}
                    self.assertEqual(self.evidence([self.permit, unreadable], **options)[0], "invalid")
        for changed in ({"engine": ["engine-beta"]}, {"engine": {"engine-beta": 1}}, {"work_id": {"W-A": "W-A"}}):
            for options in ({}, {"families": FAMILIES}):
                with self.subTest(row=changed, families="families" in options):
                    self.assertEqual(self.evidence([self.permit], {**self.row, **changed}, **options)[0], "invalid")


class PermitPolicyTests(unittest.TestCase):
    """Delivery verifies a v2 run only against a permit issued under the current policy, author-launch/v2, with risk
    normal or high (contract sections 8 and 10). Launch still reads a permit line from before, without a run id, under
    an older policy, without a zoned issuance time or without such a risk, as the author, lock and consumption evidence
    it is."""

    NOT_CURRENT = (("older policy", {"policy": "author-launch/v1"}), ("newer policy", {"policy": "author-launch/v3"}),
                   ("no policy", None), ("null policy", {"policy": None}), ("empty policy", {"policy": ""}))

    def test_delivery_verifies_only_a_current_policy_permit(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b", model="beta-code"), {}, policy(), "p-1")
        permit, row = out["permit"], run_row(out)
        self.assertEqual(permit["policy"], "author-launch/v2")
        self.assertEqual(gate.permit_evidence(row, [row], [permit]), ("verified", []))
        for label, change in self.NOT_CURRENT:
            restated = without(permit, "policy") if change is None else {**permit, **change}
            claimed = dict(row, launch_permit_sha256=canonical_sha256(restated))
            inner = dict(claimed, run_id="run-inner")
            for require in (False, True):
                with self.subTest(permit=label, require=require):
                    status, errors = gate.permit_evidence(claimed, [claimed], [restated], require=require)
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)
                    status, errors = gate.permit_evidence(inner, [inner], [restated], require=require,
                                                          outer_run_id="run-b")
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)

    def test_delivery_verifies_only_a_permit_of_risk_normal_or_high(self):
        # Each restated permit carries its own digest, so only its risk decides; odd values fail without raising. Launch
        # reads the very same line as before: an author, whatever its risk.
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        permit, row = out["permit"], run_row(out)
        self.assertEqual(permit["risk"], "normal")
        for risk in ("normal", "high", "critical", "HIGH", "", None, ["high"]):
            restated = {**permit, "risk": risk}
            claimed = dict(row, launch_permit_sha256=canonical_sha256(restated))
            for options in ({}, {"require": True}, {"families": FAMILIES}):
                with self.subTest(risk=risk, options=sorted(options)):
                    status, errors = gate.permit_evidence(claimed, [claimed], [restated], **options)
                    if risk in ("normal", "high"):
                        self.assertEqual((status, errors), ("verified", []))
                    else:
                        self.assertEqual(status, "invalid")
                        self.assertTrue(errors)
            for stage in ("early", "permit"):
                with self.subTest(risk=risk, stage=stage):
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [restated]}, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"], result["warnings"]),
                                     (False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], []))

    def older_lines(self):
        """(label, line): permit lines from before as launch still reads them; those naming a run name run-0."""
        issued = gate.issue_permit(writer("engine-beta", run_id="run-0"), {}, policy(), "p-0")["permit"]
        return [("no run id or policy", permit_line("p-0")),
                ("older policy", dict(permit_line("p-0"), policy="author-launch/v1")),
                ("older policy with a run", dict(permit_line("p-0"), policy="author-launch/v1", run_id="run-0")),
                ("issued, restated as older", dict(issued, policy="author-launch/v1")),
                ("issued at a time without a zone", dict(issued, issued_at="2026-01-02T00:00:00")),
                ("null issuance time", permit_line("p-0", issued_at=None)),
                ("issued, restated with another risk", dict(issued, risk="critical")),
                ("odd risk", permit_line("p-0", risk=["high"]))]

    def test_launch_still_counts_older_permit_lines(self):
        locked = {"state": "locked", "family": "engine-beta"}
        for label, line in self.older_lines():
            for stage in ("early", "permit"):
                with self.subTest(line=label, stage=stage):
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [line]}, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"], result["lock_before"],
                                      result["warnings"]), (False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], locked, []))
                    result = gate.evaluate(writer("engine-alpha"), {"registry": {"high_risk": ["W-A"]}, "permits": [line]},
                                           policy(), stage)
                    self.assertEqual(result["codes"], ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
                    result = gate.evaluate(writer("engine-beta"), {"permits": [line]}, policy(), stage)
                    self.assertEqual((result["allowed"], result["authors_before"], result["warnings"]),
                                     (True, ["engine-beta"], []))
                    # A complete void after it cancels it only when it names the run the line names; a line naming no
                    # run is never cancelled (VoidAttributionTests).
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [line, void_line("p-0", run_id="run-0")]},
                                           policy(), stage)
                    self.assertEqual((result["allowed"], result["authors_before"]),
                                     (True, []) if line.get("run_id") else (False, ["engine-beta"]))

    def test_an_older_permit_line_still_consumes_its_exception(self):
        base = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        req = writer("engine-alpha", exception_id="EXC-W-A-1", now="2026-01-02T00:00:00+00:00",
                     input_sha256=approval("EXC-W-A-1")["input_sha256"])
        for label, line in self.older_lines():
            marker = dict(line, permit_id="p-old", work_id="W-C", family="engine-alpha", exception_id="EXC-W-A-1")
            # Voided or not: any line naming the approval used it (contract section 7).
            for voided in ([], [void_line("p-old", "W-C", run_id="run-0")]):
                with self.subTest(line=label, voided=bool(voided)):
                    result = gate.evaluate(req, {**base, "permits": [marker, *voided]}, policy(), "permit")
                    self.assertEqual(result["codes"], ConsumptionMarkerTests.CONSUMED)


class IssuedAtTests(unittest.TestCase):
    """issued_at is a time with its zone (contract section 8): an offset, or Z for UTC, on every supported Python (3.10
    included), kept as written. The authoritative permit is written only at such a time and a v2 delivery verifies
    only a permit carrying one; launch keeps reading lines from before without one (PermitPolicyTests). A bad issuance
    time is refused after the decision's own codes as exactly AUTHOR-PERMIT-WRITE with reason issued-at (contract
    section 4 step 12, README), and nothing is issued, consumed or locked."""

    ZONED = ("2026-01-02T00:00:00+00:00", "2026-01-02T00:00:00Z", "2026-01-02T08:00:00+08:00",
             "2026-01-01T19:00:00-05:00")
    NOT_ZONED = ("2026-01-02T00:00:00", "2026-01-02", "", None, 7, "not a time", "2026-02-30T00:00:00+00:00")
    REFUSED = ("AUTHOR-PERMIT-WRITE", ["AUTHOR-PERMIT-WRITE"], "issued-at", None, False, None)

    def test_a_permit_is_written_only_at_a_zoned_time(self):
        for label, req, snapshot in admitted_launches():
            for at in self.ZONED:
                with self.subTest(launch=label, at=at):
                    out = gate.issue_permit(req, snapshot, policy(), "p-9", at)
                    self.assertIsNone(out["refusal"], out["result"]["codes"])
                    self.assertEqual(out["permit"]["issued_at"], at)
                    self.assertEqual(out["permit_sha256"], canonical_sha256(out["permit"]))
            for at in self.NOT_ZONED:
                with self.subTest(launch=label, at=at):
                    out = gate.issue_permit(req, snapshot, policy(), "p-9", at)
                    result = out["result"]
                    self.assertEqual((out["permit"], out["permit_sha256"], result["allowed"]), (None, None, False))
                    self.assertEqual((result["code"], result["codes"], result["reason"], result["missing_approval"],
                                      result["affects_lock"], result["exception_id"]), self.REFUSED)
                    self.assertEqual((out["refusal"]["code"], out["refusal"]["codes"]),
                                     ("AUTHOR-PERMIT-WRITE", ["AUTHOR-PERMIT-WRITE"]))

    def test_z_is_the_zero_offset_and_the_permit_keeps_it_as_written(self):
        # The same launch at Z and at +00:00 issues the same permit but for issued_at, each kept as given: its digest
        # is over that text, never over a re-encoded time. Both verify at delivery.
        z, zero = "2026-01-02T00:00:00Z", "2026-01-02T00:00:00+00:00"
        for label, req, snapshot in admitted_launches():
            with self.subTest(launch=label):
                at_z, at_zero = (gate.issue_permit(req, snapshot, policy(), "p-9", at) for at in (z, zero))
                self.assertIsNotNone(at_z["permit"], at_z["result"]["codes"])
                self.assertEqual(at_z["permit"], {**at_zero["permit"], "issued_at": z})
                self.assertEqual(at_z["permit_sha256"], canonical_sha256({**at_zero["permit"], "issued_at": z}))
                self.assertNotEqual(at_z["permit_sha256"], at_zero["permit_sha256"])
                for out in (at_z, at_zero):
                    row = run_row(out)
                    self.assertEqual(gate.permit_evidence(row, [row], [out["permit"]], families=FAMILIES),
                                     ("verified", []))

    def test_the_decision_answers_before_the_issuance_time(self):
        out = gate.issue_permit(writer("engine-alpha"), {"permits": [permit_line("p-0")]}, policy(), "p-1",
                                "2026-01-02T00:00:00")
        self.assertEqual((out["permit"], out["result"]["codes"]), (None, ["AUTHOR-LOCK-MISMATCH"]))

    def test_delivery_verifies_only_a_permit_issued_at_a_zoned_time(self):
        for at in self.ZONED:
            with self.subTest(at=at):
                out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1", at)
                self.assertIsNotNone(out["permit"], out["result"]["codes"])
                row = run_row(out)
                self.assertEqual(gate.permit_evidence(row, [row], [out["permit"]]), ("verified", []))
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, policy(), "p-1")
        restated = [without(out["permit"], "issued_at")] + [{**out["permit"], "issued_at": at} for at in self.NOT_ZONED]
        for permit in restated:
            row = dict(run_row(out), launch_permit_sha256=canonical_sha256(permit))
            inner = dict(row, run_id="run-inner")
            for options in ({}, {"require": True}, {"families": FAMILIES}):
                with self.subTest(issued_at=permit.get("issued_at", "left out"), options=sorted(options)):
                    status, errors = gate.permit_evidence(row, [row], [permit], **options)
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)
                    status, errors = gate.permit_evidence(inner, [inner], [permit], outer_run_id="run-b", **options)
                    self.assertEqual(status, "invalid")
                    self.assertTrue(errors)


class PortableTimeTests(unittest.TestCase):
    """A time with its zone (contract section 2) is read by one grammar on every supported Python, 3.10 to 3.12, and
    wherever a time is read: issued_at at issuance and at a v2 delivery, a void's voided_at at launch and at delivery,
    and an exception's now, not_before and expires_at. Each text is kept as written."""

    # (text, the instant it names): ISO 8601 extended and basic calendar and week dates with a time to the second (or,
    # extended, to the minute, as isoformat(timespec="minutes") writes it and every supported Python read it), 1 to 6
    # fraction digits, and Z, ±hh:mm or ±hhmm.
    READ = [("2026-01-02T00:00:00Z", t0()), ("2026-01-02T00:00:00+00:00", t0()), ("2026-01-02T08:00:00+08:00", t0()),
            ("2026-01-01T19:00:00-05:00", t0()), ("2026-01-02T05:45:00+05:45", t0()),
            ("2026-01-02T14:00:00+14:00", t0()), ("2026-01-01T12:00:00-12:00", t0()), ("2026-01-02T08:00+08:00", t0()),
            ("2026-01-02T00:00:00.5Z", t0(500000)), ("2026-01-01T19:00:00.25-05:00", t0(250000)),
            ("2026-01-02T08:00:00.123+08:00", t0(123000)), ("2026-01-02T08:00:00.000001+08:00", t0(1)),
            ("2026-01-02T08:00:00.123456+08:00", t0(123456)),
            ("20260102T000000Z", t0()), ("20260102T000000+0000", t0()), ("20260102T080000+0800", t0()),
            ("20260101T190000-0500", t0()), ("20260102T080000.5+0800", t0(500000)),
            ("20260101T190000.123456-0500", t0(123456)),
            # 2026-W01-1 is 2025-12-29, and 2026 has 53 weeks.
            ("2026-W01-5T00:00:00Z", t0()), ("2026-W01-5T08:00:00+08:00", t0()), ("2026W015T080000+0800", t0()),
            ("2026W015T000000.5Z", t0(500000)), ("2026-W01-1T00:00:00Z", dt.datetime(2025, 12, 29, tzinfo=UTC)),
            ("2026-W53-5T00:00:00Z", dt.datetime(2027, 1, 1, tzinfo=UTC)),
            ("2024-02-29T12:00:00Z", dt.datetime(2024, 2, 29, 12, tzinfo=UTC))]
    # Never a time with its zone: no zone; no such date, week, clock time (2026-01-02 has no leap second) or offset; a
    # malformed offset or fraction; padding or other characters.
    REFUSED = ["2026-01-02T00:00:00", "20260102T000000", "2026-W01-5T00:00:00", "2026-01-02T00:00:00.5",
               "2026-01-02T08:00", "2026-01-02", "20260102", "2026-W01-5", "2026-01-02Z", "T00:00:00Z",
               "2026-02-30T00:00:00Z", "2025-02-29T00:00:00Z", "2026-13-01T00:00:00Z", "2026-00-10T00:00:00Z",
               "2026-01-00T00:00:00Z", "2026-01-32T00:00:00Z", "20260230T000000Z", "0000-01-01T00:00:00Z",
               "2026-W00-1T00:00:00Z", "2025-W53-1T00:00:00Z", "2025W531T000000Z", "2026-W54-1T00:00:00Z",
               "2026-W01-0T00:00:00Z", "2026-W01-8T00:00:00Z",
               "2026-01-02T25:00:00Z", "2026-01-02T23:60:00Z", "2026-01-02T23:59:60Z", "2026-01-02T23:59:61Z",
               "2026-01-02T24:00:01Z", "2026-01-02T24:30:00Z", "20260102T250000Z", "20260102T236000Z",
               "2026-01-02T8:00:00Z", "2026-01-02T08:0:00Z",
               "2026-01-02T00:00:00+24:00", "2026-01-02T00:00:00+08:60", "20260102T000000+0860",
               "2026-01-02T00:00:00+05:30:60", "2026-01-02T00:00:00+8:00", "2026-01-02T00:00:00+08:0",
               "2026-01-02T00:00:00+080", "20260102T000000+08000", "2026-01-02T00:00:00+", "2026-01-02T00:00:00-",
               "2026-01-02T00:00:00+08:00:", "2026-01-02T00:00:00+08:00Z",
               "2026-01-02T00:00:00Z+08:00", "2026-01-02T00:00:00ZZ",
               "2026-01-02T00:00:00.Z", "2026-01-02T00:00:00.+00:00", "20260102T000000.Z", "2026-01-02T00:00:00..5Z",
               "2026-01-02T00:00:00.5.5Z",
               " 2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z ", "2026-01-02T00:00:00Z\n", "2026-01-02T00:00:00+00:00\n",
               "\N{FULLWIDTH DIGIT TWO}026-01-02T00:00:00Z", "2026-01-02T00:00:00.\N{ARABIC-INDIC DIGIT FIVE}Z",
               "2026-01-02T00:00:00+0\N{ARABIC-INDIC DIGIT EIGHT}:00",
               "2026-01-02T00:00:00\N{FULLWIDTH LATIN CAPITAL LETTER Z}", "", "Z", "not a time"]
    # (text, the instant it names if read): spellings the grammar may read or refuse, but alike on every surface and
    # every Python, and never as another instant (digits past the microsecond are cut off, never rounded up). None: no
    # one instant to freeze, a fraction of a minute (Python read it as one of a second) or the ends of datetime's range.
    EITHER = [("2026-01-02 00:00:00Z", t0()), ("2026-01-02 08:00:00+08:00", t0()), ("2026-01-02t00:00:00z", t0()),
              ("2026-01-02T00:00:00z", t0()), ("2026-01-02X00:00:00Z", t0()), ("2026-01-02T08:00:00 +08:00", t0()),
              ("2026-01-02T08+08:00", t0()), ("20260102T08+0800", t0()), ("20260102T0800+0800", t0()),
              ("2026-01-02T08:00:00+08", t0()), ("20260102T080000+08", t0()), ("2026-01-02T00:00:00-00:00", t0()),
              ("2026-01-02T05:30:15+05:30:15", t0()), ("2026-01-02T23:59:00+23:59", t0()),
              ("2026-01-01T00:01:00-23:59", t0()), ("2026-01-01T19:00:00\N{MINUS SIGN}05:00", t0()),
              ("2026-01-02T08:00:00+0800", t0()), ("20260102T080000+08:00", t0()), ("2026-01-02T080000+0800", t0()),
              ("20260102T08:00:00+08:00", t0()),
              ("2026-01-02T00:00:00,5Z", t0(500000)), ("20260102T000000,5Z", t0(500000)),
              ("2026-01-02T00:00:00.1234567Z", t0(123456)), ("2026-01-01T23:59:59.999999999Z", t0(-1)),
              ("2026-W01T00:00:00Z", dt.datetime(2025, 12, 29, tzinfo=UTC)), ("2026-002T00:00:00Z", t0()),
              ("2026002T000000Z", t0()), ("2026-01-01T24:00:00Z", t0()),
              ("2026-01-02T08:00.5+08:00", None), ("0001-01-01T00:00:00Z", None), ("0001-01-01T00:00:00+01:00", None),
              ("9999-12-31T23:59:59.999999Z", None), ("9999-12-31T23:59:59-01:00", None)]
    NOT_TEXT = (None, 7, 7.5, True, ["2026-01-02T00:00:00Z"], {"at": "2026-01-02T00:00:00Z"}, b"2026-01-02T00:00:00Z")
    EXPIRED, MALFORMED = "AUTHOR-EXCEPTION-EXPIRED", "AUTHOR-EXCEPTION-FORMAT"
    REFUSAL = {"issued_at": (["AUTHOR-PERMIT-WRITE"], "issued-at", None), "delivery": "invalid",
               "voided_at": (["AUTHOR-PERMIT-FORMAT"], None), "void at delivery": False, "now": EXPIRED,
               "not_before": (MALFORMED, MALFORMED), "expires_at": (MALFORMED, MALFORMED)}

    @classmethod
    def setUpClass(cls):
        cls.managed, cls.approval = policy(), approval("EXC-W-A-1")
        cls.snapshot = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        out = gate.issue_permit(writer("engine-beta", run_id="run-b"), {}, cls.managed, "p-1")
        cls.permit, cls.row = out["permit"], run_row(out)

    def reading(self, text):
        """What every surface makes of TEXT read as the very instant its windows are drawn around."""
        return {"issued_at": ([], None, text), "delivery": "verified", "voided_at": ([], []), "void at delivery": True,
                "now": None, "not_before": (None, self.EXPIRED), "expires_at": (None, self.EXPIRED)}

    def window(self, now, not_before, expires_at):
        """The primary code (None: admitted) of an exception launch at NOW, approved from NOT_BEFORE to EXPIRES_AT."""
        item = {**self.approval, "not_before": not_before, "expires_at": expires_at}
        snapshot = {**self.snapshot, "exceptions": {"version": 1, "approvals": [item], "revoked": []}}
        return gate.evaluate(writer("engine-alpha", exception_id="EXC-W-A-1", now=now), snapshot, self.managed)["code"]

    def decisions(self, text, instant=T0):
        """{surface: what it makes of TEXT}, the exception windows drawn tight around INSTANT (None: no window). A
        request states now as text only, and no ledger line or exception document holds bytes."""
        out = gate.issue_permit(writer("engine-alpha"), {}, self.managed, "p-9", text)
        permit = out["permit"]
        if permit is not None:
            self.assertEqual(out["permit_sha256"], canonical_sha256(permit))
        seen = {"issued_at": (out["result"]["codes"], out["result"]["reason"], permit and permit["issued_at"])}
        if isinstance(text, bytes):
            return seen
        restated = {**self.permit, "issued_at": text}
        row = dict(self.row, launch_permit_sha256=canonical_sha256(restated))
        seen["delivery"] = gate.permit_evidence(row, [row], [restated], families=FAMILIES)[0]
        ledger = [self.permit, void_line("p-1", run_id="run-b", voided_at=text)]
        launch = gate.evaluate(writer("engine-alpha"), {"permits": ledger}, self.managed)
        seen["voided_at"] = (launch["codes"], launch["authors_before"])
        seen["void at delivery"] = DeliveryVoidTests.VOIDED in gate.permit_evidence(self.row, [self.row], ledger)[1]
        if instant is not None:
            exact, before, after = (utc_text(instant + n * MICRO) for n in (0, -1, 1))
            if isinstance(text, str):
                seen["now"] = self.window(text, exact, after)
            seen["not_before"] = (self.window(exact, text, after), self.window(before, text, after))
            seen["expires_at"] = (self.window(before, before, text), self.window(exact, before, text))
        return seen

    def test_supported_forms_are_read_as_their_frozen_instant_everywhere(self):
        for text, instant in self.READ:
            with self.subTest(text=text):
                self.assertEqual(self.decisions(text, instant), self.reading(text))

    def test_anything_else_is_refused_everywhere_without_raising(self):
        for text in self.REFUSED + list(self.NOT_TEXT):
            with self.subTest(text=text):
                seen = self.decisions(text)
                self.assertEqual(seen, {key: self.REFUSAL[key] for key in seen})

    def test_other_spellings_are_read_alike_everywhere_or_nowhere(self):
        for text, instant in self.EITHER:
            with self.subTest(text=text):
                seen = self.decisions(text, instant)
                outcomes = (self.reading(text), self.REFUSAL)
                self.assertIn(seen, [{key: outcome[key] for key in seen} for outcome in outcomes])

    def test_no_decision_rests_on_what_the_running_pythons_fromisoformat_reads(self):
        bindings = py310_bindings()
        for text, instant in self.READ + self.EITHER + [(text, T0) for text in self.REFUSED]:
            with self.subTest(text=text):
                here = self.decisions(text, instant)
                with mock.patch.dict(gate.__dict__, bindings):
                    self.assertEqual(self.decisions(text, instant), here)

    def test_one_instant_in_many_forms_keeps_each_text_and_its_own_digest(self):
        forms = [text for text, instant in self.READ if instant == T0]
        outs = [gate.issue_permit(writer("engine-alpha"), {}, self.managed, "p-9", text) for text in forms]
        self.assertEqual([out["permit"] for out in outs], [{**outs[0]["permit"], "issued_at": text} for text in forms])
        self.assertEqual(len({out["permit_sha256"] for out in outs}), len(forms))
        # Bounds compare as instants, never as text: two forms of one instant leave no window, and a start that sorts
        # after its end as text still opens one.
        for begin, end in zip(forms, reversed(forms)):
            with self.subTest(begin=begin, end=end):
                self.assertEqual(self.window(utc_text(T0), begin, end), self.MALFORMED)
        self.assertIsNone(self.window("2026-W01-5T08:00:00+08:00", "20260102T000000Z",
                                      "2026-01-01T19:00:00.000001-05:00"))

    def test_launch_counts_a_permit_line_whatever_its_issuance_time(self):
        # Launch reads a line by its identity alone (contract section 8): no time, read or refused, adds, removes or
        # moves an author or a lock.
        locked = {"state": "locked", "family": "engine-beta"}
        for text in [text for text, _ in self.READ + self.EITHER] + self.REFUSED + list(self.NOT_TEXT):
            for label, line in (("issued", {**self.permit, "issued_at": text}),
                                ("older", permit_line("p-0", issued_at=text))):
                with self.subTest(text=text, line=label):
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [line]}, self.managed, "permit")
                    self.assertEqual((result["codes"], result["authors_before"], result["lock_before"],
                                      result["warnings"]), (["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], locked, []))


class RegistryTrustTests(unittest.TestCase):
    """Only the managed registry classifies a task as high risk (contract sections 2 and 4 step 6). The log registry
    may add parents links and engine authors; its human authors and writer locks are refused."""

    UNTRUSTED_HIGH = {"log_registry": {"high_risk": ["W-A"]}}

    def test_a_log_registry_high_risk_entry_does_not_raise_the_risk(self):
        beta = beta_wrote()["runs"]
        linked = {"registry": {"parents": {"W-A-CHILD": ["W-A"]}}, "log_registry": {"high_risk": ["W-A-CHILD"]}}
        cases = [("first writer", writer("engine-alpha"), {}, policy(), True, []),
                 ("declared normal", writer("engine-alpha", risk="normal"), {}, policy(), True, []),
                 ("second family", writer("engine-alpha"), {"runs": beta}, policy(), False, ["AUTHOR-LOCK-MISMATCH"]),
                 ("second family, scope high", writer("engine-alpha"), {"runs": beta}, policy(writer_lock_scope="high"),
                  True, []),
                 ("normal-risk review", reviewer("engine-alpha"), {"runs": beta}, policy(), True, [])]
        for label, req, sources, pol, allowed, codes in cases:
            # With no managed registry at all, and with an empty one: neither lets the log registry classify.
            for managed in ({}, {"registry": {}}):
                snapshot = {**sources, **managed, **self.UNTRUSTED_HIGH}
                for stage in ("early", "permit"):
                    with self.subTest(case=label, managed=managed, stage=stage):
                        result = gate.evaluate(req, snapshot, pol, stage)
                        self.assertEqual((result["allowed"], result["codes"], result["risk"]), (allowed, codes, "normal"))
                if allowed:
                    with self.subTest(case=label, managed=managed, stage="issue"):
                        out = gate.issue_permit(req, snapshot, pol, "p-1")
                        self.assertIsNotNone(out["permit"], out["result"]["codes"])
                        self.assertEqual(out["permit"]["risk"], "normal")
        for stage in ("early", "permit"):
            with self.subTest(case="on a linked task", stage=stage):
                result = gate.evaluate(writer("engine-alpha"), {**linked, "runs": beta}, policy(writer_lock_scope="high"),
                                       stage)
                self.assertEqual((result["allowed"], result["codes"], result["risk"], result["linked_ids"]),
                                 (True, [], "normal", ["W-A", "W-A-CHILD"]))

    def test_the_managed_registry_still_classifies(self):
        for label, snapshot in (("managed", beta_wrote()),
                                ("managed and log", {**beta_wrote(), **self.UNTRUSTED_HIGH})):
            with self.subTest(registry=label):
                result = gate.evaluate(writer("engine-alpha"), snapshot, policy(writer_lock_scope="high"))
                self.assertEqual((result["codes"], result["risk"]),
                                 (["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"], "high"))
                result = gate.evaluate(reviewer("engine-alpha"), snapshot, policy())
                self.assertEqual((result["allowed"], result["codes"], result["reason"]),
                                 (False, ["AUTHOR-LAUNCH-DENIED"], "risk-conflict"))

    def test_a_stated_risk_is_checked_before_the_managed_registry_classifies(self):
        # A stated risk is normal or high (README, request). Any other value is risk-invalid whether or not the managed
        # registry classifies the task: it never becomes the registered high. Each registered launch below is admitted
        # with the risk left out (a writer) or stated as high, so only the value refuses it.
        registered = {"registry": {"high_risk": ["W-A"]}}
        for risk in ("critical", "HIGH"):
            for label, req, snapshot in (("writer", writer("engine-alpha", risk=risk), {}),
                                         ("writer, registered", writer("engine-alpha", risk=risk), registered),
                                         ("review", reviewer("engine-alpha", risk), beta_wrote(high=False)),
                                         ("review, registered", reviewer("engine-alpha", risk), beta_wrote())):
                for stage in ("early", "permit"):
                    with self.subTest(risk=risk, launch=label, stage=stage):
                        result = gate.evaluate(req, snapshot, policy(), stage)
                        self.assertEqual((result["allowed"], result["codes"], result["reason"]),
                                         (False, ["AUTHOR-LAUNCH-DENIED"], "risk-invalid"))
                with self.subTest(risk=risk, launch=label, stage="issue"):
                    out = gate.issue_permit(req, snapshot, policy(), "p-1")
                    self.assertEqual((out["permit"], out["result"]["codes"], out["result"]["reason"]),
                                     (None, ["AUTHOR-LAUNCH-DENIED"], "risk-invalid"))
        for label, req, snapshot in (("writer, left out", writer("engine-alpha"), registered),
                                     ("writer, high", writer("engine-alpha", risk="high"), registered),
                                     ("review, high", reviewer("engine-alpha", "high"), beta_wrote())):
            with self.subTest(control=label):
                out = gate.issue_permit(req, snapshot, policy(), "p-1")
                self.assertIsNotNone(out["permit"], out["result"]["codes"])
                self.assertEqual((out["result"]["risk"], out["permit"]["risk"]), ("high", "high"))

    def test_a_risk_that_is_not_a_string_is_a_malformed_request(self):
        # The request's shape is checked before its risk (contract section 4, steps 1 and 6): a stated risk that is not
        # a string, a falsy one included, is refused with reason request, never risk-required or risk-invalid, whether
        # or not the managed registry classifies the task.
        registered = {"registry": {"high_risk": ["W-A"]}}
        for risk in (0, 1, 1.5, True, False, ["high"], {"high": True}):
            for label, req, snapshot in (("writer", writer("engine-alpha", risk=risk), {}),
                                         ("writer, registered", writer("engine-alpha", risk=risk), registered),
                                         ("review", reviewer("engine-alpha", risk), beta_wrote(high=False)),
                                         ("review, registered", reviewer("engine-alpha", risk), beta_wrote())):
                for stage in ("early", "permit"):
                    with self.subTest(risk=risk, launch=label, stage=stage):
                        result = gate.evaluate(req, snapshot, policy(), stage)
                        self.assertEqual((result["allowed"], result["codes"], result["reason"], result["missing_approval"]),
                                         (False, ["AUTHOR-LAUNCH-DENIED"], "request", None))
                with self.subTest(risk=risk, launch=label, stage="issue"):
                    out = gate.issue_permit(req, snapshot, policy(), "p-1")
                    self.assertEqual((out["permit"], out["result"]["codes"], out["result"]["reason"]),
                                     (None, ["AUTHOR-LAUNCH-DENIED"], "request"))
        # A string keeps its own reasons: another string is risk-invalid, and so is an empty one for a writer, while a
        # review, which must state its risk, is risk-required without one.
        for label, req, snapshot, reason in (("writer, another string", writer("engine-alpha", risk="critical"), {},
                                              "risk-invalid"),
                                             ("writer, empty", writer("engine-alpha", risk=""), {}, "risk-invalid"),
                                             ("review, empty", reviewer("engine-alpha", ""), beta_wrote(high=False),
                                              "risk-required")):
            with self.subTest(string=label):
                result = gate.evaluate(req, snapshot, policy())
                self.assertEqual((result["codes"], result["reason"]), (["AUTHOR-LAUNCH-DENIED"], reason))

    def test_log_registry_parents_and_authors_still_count(self):
        parents = {"registry": {"high_risk": ["W-A-CHILD"]}, "log_registry": {"parents": {"W-A-CHILD": ["W-A"]}},
                   "runs": beta_wrote()["runs"]}
        result = gate.evaluate(writer("engine-alpha"), parents, policy())
        self.assertEqual((result["codes"], result["risk"], result["linked_ids"]),
                         (["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"], "high", ["W-A", "W-A-CHILD"]))
        authors = {"log_registry": {"authors": {"W-A": ["engine-beta"]}}}
        result = gate.evaluate(writer("engine-alpha"), authors, policy())
        self.assertEqual((result["codes"], result["authors_before"], result["lock_before"]),
                         (["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], {"state": "locked", "family": "engine-beta"}))
        result = gate.evaluate(writer("engine-beta"), authors, policy())
        self.assertEqual((result["allowed"], result["authors_before"]), (True, ["engine-beta"]))
        for label, untrusted, code in (("human author", {"authors": {"W-A": ["human"]}}, "AUTHOR-LAUNCH-DENIED"),
                                       ("writer lock", {"writer_locks": {"W-A": "engine-alpha"}},
                                        "AUTHOR-SOURCE-REGISTRY-ENTRY")):
            with self.subTest(refused=label):
                self.assertEqual(gate.evaluate(writer("engine-alpha"), {"log_registry": untrusted}, policy())["codes"],
                                 [code])


class PermitContentTests(unittest.TestCase):
    """A v2 delivery verifies only a permit it can check as issued (contract sections 8 and 10): linked_ids_sha256 is a
    SHA-256 as 64 lowercase hexadecimal digits, and the line encodes as the canonical UTF-8 JSON its digest is over. Any
    other permit is invalid, never an exception. Launch reads the very same lines as before, as author, lock and
    consumption history; legacy rows stay legacy; and a permit's signed bytes stay those of its canonical JSON."""

    STRING_FIELDS = ("run_id", "linked_ids_sha256", "risk", "auth_resolved", "model", "policy", "entry", "issued_at")

    def setUp(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b", model="beta-code", auth_resolved="pool-b"), {},
                                policy(), "p-1")
        self.permit, self.row = out["permit"], run_row(out)

    def odd_digests(self):
        """(label, permit): the issued permit with a linked_ids_sha256 not of the documented shape."""
        digest = self.permit["linked_ids_sha256"]
        self.assertNotEqual(digest.upper(), digest)
        values = [("empty", ""), ("upper case", digest.upper()), ("63 digits", digest[:63]), ("65 digits", digest + "0"),
                  ("not hexadecimal", "g" * 64), ("prefixed", "sha256:" + digest), ("0x", "0x" + digest[2:]),
                  ("leading space", " " + digest[1:]), ("trailing newline", digest[:63] + "\n"),
                  ("non-ASCII digits", chr(0x660) * 64), ("null", None), ("number", 0), ("list", [digest])]
        return ([("left out", without(self.permit, "linked_ids_sha256"))]
                + [(label, {**self.permit, "linked_ids_sha256": value}) for label, value in values])

    def unencodable(self):
        """(label, permit): the issued permit with a lone surrogate in one value the launch does not read."""
        lines = []
        for lone in LONE_SURROGATES:
            name = "U+%04X" % ord(lone)
            lines += [("%s %s" % (field, name), {**self.permit, field: self.permit[field] + lone})
                      for field in self.STRING_FIELDS]
            lines += [("authors_before " + name, {**self.permit, "authors_before": [lone]}),
                      ("lock_before " + name, {**self.permit, "lock_before": {"state": "none", "family": lone}})]
        return lines

    def assertInvalid(self, row, records, **options):
        status, errors = gate.permit_evidence(row, [row], records, **options)
        self.assertEqual(status, "invalid")
        self.assertTrue(errors)
        # Fixed explanations a caller can print: never the line's own unencodable content.
        self.assertTrue(all(isinstance(error, str) for error in errors), errors)
        self.assertIsInstance("\n".join(errors).encode("utf-8"), bytes)

    OPTIONS = ({}, {"require": True}, {"families": FAMILIES})

    def test_delivery_verifies_only_a_linked_set_digest_of_sha256_shape(self):
        self.assertEqual(self.permit["linked_ids_sha256"], linked_digest(["W-A"]))
        self.assertEqual(gate.permit_evidence(self.row, [self.row], [self.permit]), ("verified", []))
        # Delivery reads no registry: any digest of that shape is one it cannot tell from the set's own.
        other = {**self.permit, "linked_ids_sha256": linked_digest(["W-A", "W-A-CHILD"])}
        claimed = dict(self.row, launch_permit_sha256=canonical_sha256(other))
        self.assertEqual(gate.permit_evidence(claimed, [claimed], [other]), ("verified", []))
        for label, restated in self.odd_digests():
            claimed = dict(self.row, launch_permit_sha256=canonical_sha256(restated))
            inner = dict(claimed, run_id="run-inner")
            for options in self.OPTIONS:
                with self.subTest(digest=label, options=sorted(options)):
                    self.assertInvalid(claimed, [restated], **options)
                    self.assertInvalid(inner, [restated], outer_run_id="run-b", **options)

    def test_delivery_fails_closed_on_a_permit_it_cannot_encode(self):
        # Whatever digest the row carries (the one issued, or one a lenient writer took), the line is invalid.
        for label, restated in self.unencodable():
            digests = {"as issued": self.row["launch_permit_sha256"], **lenient_digests(restated)}
            for how, digest in digests.items():
                claimed = dict(self.row, launch_permit_sha256=digest)
                inner = dict(claimed, run_id="run-inner")
                for options in self.OPTIONS:
                    with self.subTest(value=label, digest=how, options=sorted(options)):
                        self.assertInvalid(claimed, [restated], **options)
                        self.assertInvalid(inner, [restated], outer_run_id="run-b", **options)
        # A line of another id is never this permit: one that cannot be encoded leaves the verdict alone.
        other = {**permit_line("p-9", "W-C", run_id="run-9"), "auth_resolved": "pool-" + LONE_SURROGATES[0]}
        for options in self.OPTIONS:
            with self.subTest(other_line=True, options=sorted(options)):
                self.assertEqual(gate.permit_evidence(self.row, [self.row], [other, self.permit], **options),
                                 ("verified", []))

    def test_launch_still_reads_the_same_lines_and_legacy_rows_stay_legacy(self):
        locked = {"state": "locked", "family": "engine-beta"}
        base = sequence(EXCEPTION_SEQUENCE)["snapshot"]
        consume = writer("engine-alpha", exception_id="EXC-W-A-1", now="2026-01-02T00:00:00+00:00",
                         input_sha256=approval("EXC-W-A-1")["input_sha256"])
        legacy = without(self.row, "author_launch_policy")
        for label, line in self.odd_digests() + self.unencodable():
            for stage in ("early", "permit"):
                with self.subTest(line=label, stage=stage):
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [line]}, policy(), stage)
                    self.assertEqual((result["allowed"], result["codes"], result["authors_before"], result["lock_before"],
                                      result["warnings"]), (False, ["AUTHOR-LOCK-MISMATCH"], ["engine-beta"], locked, []))
                    result = gate.evaluate(writer("engine-alpha"), {"registry": {"high_risk": ["W-A"]}, "permits": [line]},
                                           policy(), stage)
                    self.assertEqual(result["codes"], ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
                    result = gate.evaluate(writer("engine-beta"), {"permits": [line]}, policy(), stage)
                    self.assertEqual((result["allowed"], result["authors_before"], result["warnings"]),
                                     (True, ["engine-beta"], []))
            with self.subTest(line=label, stage="issue"):
                # The same family writes on, and its own new permit verifies beside the old line.
                out = gate.issue_permit(writer("engine-beta", run_id="run-2"), {"permits": [line]}, policy(), "p-2")
                self.assertIsNotNone(out["permit"], out["result"]["codes"])
                row = run_row(out)
                self.assertEqual(gate.permit_evidence(row, [row], [line, out["permit"]]), ("verified", []))
            with self.subTest(line=label, stage="consumption"):
                marker = dict(line, permit_id="p-old", work_id="W-C", family="engine-alpha", exception_id="EXC-W-A-1")
                result = gate.evaluate(consume, {**base, "permits": [marker]}, policy(), "permit")
                self.assertEqual(result["codes"], ConsumptionMarkerTests.CONSUMED)
            with self.subTest(line=label, stage="legacy row"):
                self.assertEqual(gate.permit_evidence(legacy, [legacy], [line]), ("legacy", []))
                status, errors = gate.permit_evidence(legacy, [legacy], [line], require=True)
                self.assertEqual(status, "legacy")
                self.assertTrue(errors)

    def test_a_permit_signs_its_canonical_utf8_json(self):
        # Labels outside ASCII are kept as UTF-8, never escaped, and the linked set's digest is the contract's: a
        # permit that verifies is signed over the same bytes as before.
        snapshot = {"registry": {"parents": {"W-A-CHILD": ["W-A"]}}}
        out = gate.issue_permit(writer("engine-beta", run_id="run-b", auth_resolved="档位-乙"), snapshot, policy(), "p-1",
                                entry="宿主入口")
        permit = out["permit"]
        self.assertIsNotNone(permit, out["result"]["codes"])
        self.assertEqual((permit["linked_ids_sha256"], permit["auth_resolved"], permit["entry"]),
                         (linked_digest(["W-A", "W-A-CHILD"]), "档位-乙", "宿主入口"))
        self.assertEqual(out["permit_sha256"], canonical_sha256(permit))
        self.assertEqual(gate.permit_sha256(permit), canonical_sha256(permit))
        escaped = json.dumps(permit, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.assertNotEqual(out["permit_sha256"], hashlib.sha256(escaped).hexdigest())
        row = run_row(out)
        for options in self.OPTIONS:
            with self.subTest(options=sorted(options)):
                self.assertEqual(gate.permit_evidence(row, [row], [permit], **options), ("verified", []))


class CanonicalBytesTests(unittest.TestCase):
    """Issuance and delivery hold a permit to one form, its canonical JSON as strict UTF-8 (contract sections 4 step 12,
    8 and 10): content with no such bytes (a lone surrogate, a non-finite number) is never signed or verified, and no
    refusal audit carries it. A launch admitted but for such content is refused with no permit, digest, lock or
    consumed approval; one refused for anything else keeps its codes. Ordinary UTF-8 keeps the bytes it was signed
    over."""

    AT = "2026-01-02T00:00:00+00:00"
    NOT_ENCODABLE = "launch permit not encodable"

    def launches(self):
        """admitted_launches() and the registered original writer resuming, each admitted as it stands."""
        resume = ("resume", writer("engine-alpha"), both_wrote(writer_locks={"W-A": "engine-alpha"}))
        return admitted_launches() + [resume]

    def offenders(self):
        """(label, request fields, entry): one value with no strict UTF-8 JSON form where the permit records it."""
        cases = [("entry %r" % number, {}, number) for number in NON_FINITE]
        for lone in LONE_SURROGATES:
            name = "U+%04X" % ord(lone)
            cases += [("model " + name, {"model": "alpha-code" + lone}, "host"),
                      ("auth_resolved " + name, {"auth_resolved": "档位-" + lone}, "host"),
                      ("entry " + name, {}, "宿主" + lone)]
        return cases

    def test_issuance_refuses_what_it_cannot_sign_and_delivery_never_verifies_it(self):
        for launch, req, snapshot in self.launches():
            control = gate.issue_permit(req, snapshot, policy(), "p-1", self.AT, "host")
            self.assertIsNotNone(control["permit"], control["result"]["codes"])
            for label, fields, entry in self.offenders():
                with self.subTest(launch=launch, value=label):
                    out = gate.issue_permit({**req, **fields}, snapshot, policy(), "p-1", self.AT, entry)
                    result = out["result"]
                    self.assertEqual((out["permit"], out["permit_sha256"], out["audit_written"]), (None, None, True))
                    self.assertEqual((result["allowed"], result["codes"], result["missing_approval"],
                                      result["affects_lock"], result["exception_id"]),
                                     (False, ["AUTHOR-PERMIT-WRITE"], None, False, None))
                    self.assertEqual(out["refusal"]["codes"], ["AUTHOR-PERMIT-WRITE"])
                    self.assertIsNotNone(strict_form(out["refusal"]))
                    # The line a lenient writer would have appended verifies under no digest it could carry.
                    line = {**control["permit"], **fields, "entry": entry}
                    for how, digest in {"as issued": control["permit_sha256"], **lenient_digests(line)}.items():
                        row = dict(run_row(control), launch_permit_sha256=digest)
                        status, errors = gate.permit_evidence(row, [row], [line])
                        self.assertEqual(status, "invalid", how)
                        self.assertIn(self.NOT_ENCODABLE, errors, how)

    def test_a_launch_refused_otherwise_keeps_its_codes_and_a_representable_audit(self):
        lone, (nan, inf, _) = LONE_SURROGATES[0], NON_FINITE
        alpha, write = writer("engine-alpha"), "AUTHOR-PERMIT-WRITE"
        mismatch = ["AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"]
        # (label, request, snapshot, permit_id, at, entry, codes, reason): the refusal each launch had all along.
        cases = [("decision, entry", alpha, beta_wrote(), "p-1", self.AT, nan, mismatch, None),
                 ("decision, model", {**alpha, "model": "alpha-code" + lone}, beta_wrote(), "p-1", self.AT, "host",
                  mismatch, None),
                 ("unprovable model", writer("engine-gamma", model="gamma-code" + lone),
                  {"registry": {"high_risk": ["W-A"]}}, "p-1", self.AT, "host", ["AUTHOR-FAMILY-UNPROVABLE"], None),
                 ("request, auth_resolved", {**alpha, "auth_resolved": nan}, {}, "p-1", self.AT, lone,
                  ["AUTHOR-LAUNCH-DENIED"], "request"),
                 ("request, model", {**alpha, "model": inf}, {}, "p-1", self.AT, "host", ["AUTHOR-LAUNCH-DENIED"],
                  "request"),
                 ("exception id", {**alpha, "exception_id": "EXC-" + lone}, {}, "p-1", self.AT, "host",
                  ["AUTHOR-EXCEPTION-FORMAT"], None),
                 ("ledger unwritable", alpha, {"unavailable": ["permit_write"]}, "p-1", self.AT, lone, [write], None),
                 ("run id", {**alpha, "run_id": "run-" + lone}, {}, "p-1", self.AT, nan, ["AUTHOR-LAUNCH-DENIED"],
                  "run-id"),
                 ("no run id, model", without_run_id({**alpha, "model": "alpha-code" + lone}), {}, "p-1", self.AT,
                  "host", ["AUTHOR-LAUNCH-DENIED"], "run-id"),
                 ("permit id taken", {**alpha, "auth_resolved": "pool-" + lone},
                  {"permits": [permit_line("p-1", "W-C")]}, "p-1", self.AT, "host", [write], "permit-id"),
                 ("permit id unusable", alpha, {}, "p-" + lone, self.AT, nan, [write], "permit-id"),
                 ("issued at", alpha, {}, "p-1", nan, "host", [write], "issued-at"),
                 ("issued at, surrogate", alpha, {}, "p-1", self.AT + lone, "host", [write], "issued-at")]
        for label, req, snapshot, permit_id, at, entry, codes, reason in cases:
            with self.subTest(case=label):
                out = gate.issue_permit(req, snapshot, policy(), permit_id, at, entry)
                result, refusal = out["result"], out["refusal"]
                self.assertEqual((out["permit"], out["permit_sha256"], result["codes"], result["reason"]),
                                 (None, None, codes, reason))
                self.assertEqual((refusal["code"], refusal["codes"], out["audit_written"]), (codes[0], codes, True))
                self.assertIsNotNone(strict_form(refusal))
                # What has a strict form is still recorded as given.
                given = {"ts": at, "entry": entry, "run_id": req.get("run_id"), "exception_id": req.get("exception_id")}
                for key, value in given.items():
                    if isinstance(value, str) and strict_form(value) is not None:
                        self.assertEqual(refusal[key], value, key)

    def test_an_early_refusal_audit_written_by_the_caller_stays_representable(self):
        lone, nan = LONE_SURROGATES[0], NON_FINITE[0]
        req = writer("engine-alpha", run_id="run-" + lone, exception_id="EXC-" + lone, model="alpha-code" + lone)
        result = gate.evaluate(req, beta_wrote(), policy())
        self.assertEqual(result["codes"],
                         ["AUTHOR-EXCEPTION-FORMAT", "AUTHOR-LOCK-MISMATCH", "AUTHOR-LAUNCH-SECOND-FAMILY"])
        self.assertIsNotNone(strict_form(result))
        for at, entry in ((self.AT, nan), (nan, "early"), (self.AT + lone, "early" + lone)):
            with self.subTest(at=repr(at), entry=repr(entry)):
                refusal = gate.refusal_record(req, result, at, entry)
                self.assertEqual((refusal["code"], refusal["codes"]), (result["code"], result["codes"]))
                self.assertIsNotNone(strict_form(refusal))

    def test_delivery_never_verifies_a_non_finite_number_that_launch_still_counts(self):
        out = gate.issue_permit(writer("engine-beta", run_id="run-b", model="beta-code", auth_resolved="pool-b"), {},
                                policy(), "p-1")
        permit, row = out["permit"], run_row(out)
        legacy = without(row, "author_launch_policy")
        for number in NON_FINITE:
            lines = [("%s %r" % (field, number), {**permit, field: number})
                     for field in ("model", "auth_resolved", "entry")]
            lines += [("authors_before %r" % number, {**permit, "authors_before": [number]}),
                      ("lock_before %r" % number, {**permit, "lock_before": {"state": "none", "family": number}})]
            for label, line in lines:
                for how, digest in {"as issued": out["permit_sha256"], **lenient_digests(line)}.items():
                    claimed = dict(row, launch_permit_sha256=digest)
                    for options in PermitContentTests.OPTIONS:
                        with self.subTest(value=label, digest=how, options=sorted(options)):
                            status, errors = gate.permit_evidence(claimed, [claimed], [line], **options)
                            self.assertEqual(status, "invalid")
                            self.assertIn(self.NOT_ENCODABLE, errors)
                with self.subTest(value=label, stage="launch"):
                    # Launch reads the line as before: engine-beta wrote W-A and holds its lock. Legacy stays legacy.
                    result = gate.evaluate(writer("engine-alpha"), {"permits": [line]}, policy(), "permit")
                    self.assertEqual((result["codes"], result["authors_before"]),
                                     (["AUTHOR-LOCK-MISMATCH"], ["engine-beta"]))
                    self.assertEqual(gate.permit_evidence(legacy, [legacy], [line]), ("legacy", []))

    def test_ordinary_utf8_keeps_the_bytes_it_is_signed_over(self):
        # The canonical form itself: keys sorted, no spaces, UTF-8 as is, a character outside the BMP included.
        record = {"z": None, "entry": "宿主入口", "model": "模型-\U0001D538", "n": [1, 2.5, True]}
        expected = '{"entry":"宿主入口","model":"模型-\U0001D538","n":[1,2.5,true],"z":null}'.encode("utf-8")
        self.assertEqual(gate.permit_sha256(record), hashlib.sha256(expected).hexdigest())
        out = gate.issue_permit(writer("engine-beta", run_id="run-b", model="模型-\U0001D538", auth_resolved="档位-乙"), {},
                                policy(), "p-1", self.AT, "宿主入口")
        permit = out["permit"]
        self.assertIsNotNone(permit, out["result"]["codes"])
        self.assertEqual(out["permit_sha256"], hashlib.sha256(strict_form(permit)).hexdigest())
        row = run_row(out)
        # Raw UTF-8 or a JSON writer's \u escapes (a surrogate pair for U+1D538), the line reads back as issued.
        for text in (strict_form(permit).decode("utf-8"), json.dumps(permit)):
            with self.subTest(escaped=text.isascii()):
                self.assertEqual(gate.permit_evidence(row, [row], [strict_json(text)], families=FAMILIES),
                                 ("verified", []))
        refused = gate.issue_permit(writer("engine-alpha", run_id="run-a"), beta_wrote(), policy(), "p-2", self.AT,
                                    "宿主入口")
        self.assertEqual((refused["refusal"]["ts"], refused["refusal"]["entry"]), (self.AT, "宿主入口"))
        self.assertIsNotNone(strict_form(refused["refusal"]))

    def test_public_digests_keep_their_bytes_and_have_none_for_unencodable_content(self):
        # The bytes approvals and earlier permits name the linked set by: the sorted ids as a JSON array, as before.
        self.assertEqual(gate.linked_ids_sha256({"W-B", "W-A"}), hashlib.sha256(b'["W-A", "W-B"]').hexdigest())
        for value in (*NON_FINITE, "W-A" + LONE_SURROGATES[0]):
            for name, function, argument in (("permit_sha256", gate.permit_sha256, {"type": "permit", "entry": value}),
                                             ("linked_ids_sha256", gate.linked_ids_sha256, [value])):
                with self.subTest(function=name, value=repr(value)):
                    try:
                        digest = function(argument)
                    except (TypeError, ValueError):
                        digest = None
                    self.assertIsNone(digest)

    def test_a_sequence_step_it_cannot_sign_appends_and_consumes_nothing(self):
        consume = writer("engine-alpha", exception_id="EXC-W-A-1", now=self.AT,
                         input_sha256=approval("EXC-W-A-1")["input_sha256"])
        steps = [{"stage": "permit", "request": {**consume, "auth_resolved": "pool-" + LONE_SURROGATES[0]},
                  "expect": {"allowed": False, "code": "AUTHOR-PERMIT-WRITE", "exception_id": None, "permit": None}},
                 {"stage": "permit", "request": consume,
                  "expect": {"allowed": True, "exception_id": "EXC-W-A-1", "permit": {"exception_id": "EXC-W-A-1"}}}]
        document = {**vectors(), "vectors": [], "sequences": [
            {"id": "unsignable", "snapshot": sequence(EXCEPTION_SEQUENCE)["snapshot"], "steps": steps}]}
        self.assertEqual(gate.run_document(document), [("unsignable#1", True, []), ("unsignable#2", True, [])])


class InterfaceDocumentationTests(unittest.TestCase):
    def test_the_interface_table_lists_every_public_function(self):
        # One table, so run_document is not left behind as a paragraph line after it.
        lines = README.read_text(encoding="utf-8").splitlines()
        start = lines.index("| 函数 | 作用 |")
        self.assertRegex(lines[start + 1], r"^\|\s*-{3,}\s*\|\s*-{3,}\s*\|$")
        rows = []
        for line in lines[start + 2:]:
            if not line.startswith("|"):
                break
            rows.append(line)
        names = []
        for row in rows:
            match = re.match(r"\|\s*`([a-z_]+)\(", row)
            self.assertIsNotNone(match, row)
            names.append(match.group(1))
        self.assertEqual(sorted(names), ["evaluate", "issue_permit", "permit_evidence", "run_document"])
        for name in names:
            self.assertTrue(callable(getattr(gate, name, None)), name)

    def test_the_risk_row_names_each_reason_a_stated_risk_is_refused_under(self):
        # The verdicts are RegistryTrustTests': request for a risk that is not a string, risk-invalid for another
        # string, risk-required for a review that states none. The request table's risk row tells a caller all three.
        rows = [line for line in README.read_text(encoding="utf-8").splitlines() if line.startswith("| `risk` |")]
        self.assertEqual(len(rows), 1)
        for reason in ("request", "risk-invalid", "risk-required"):
            with self.subTest(reason=reason):
                self.assertRegex(rows[0], r"(?<![\w-])" + re.escape(reason) + r"(?![\w-])")


class ExportCheckTests(unittest.TestCase):
    """scripts/check.py, which check.sh and export.sh run first, must accept exactly the vector ids the runner accepts."""

    PUBLIC = ("README.md", "SKILL.md", "CHANGELOG.md", "LICENSE", ".gitignore",
              "roles", "process", "routing", "examples", "scripts", "tools", "docs", ".github")

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="author-gate-export-")
        cls.addClassCleanup(temp.cleanup)
        cls.repo = Path(temp.name) / "orchestra"
        cls.repo.mkdir()
        for name in cls.PUBLIC:
            source, target = ROOT / name, cls.repo / name
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(source, target)

    def verdicts(self, place, vector_id):
        """(check.py accepts, runner accepts) for the shipped document with one entry id replaced."""
        document = vectors()
        document[place][0]["id"] = vector_id
        path = self.repo / "examples/author-gate/vectors.json"
        path.write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        check = run_child("-I", "-B", str(self.repo / "scripts/check.py"))
        runner = run_child("-B", str(self.repo / "tools/author-gate-reference/author_gate.py"), str(path))
        self.assertIn(check.returncode, (0, 1), check.stdout + check.stderr)
        self.assertIn(runner.returncode, (0, 1, 2), runner.stderr)
        return check.returncode == 0, runner.returncode != 2

    def test_vector_ids_are_checked_with_the_runner_syntax(self):
        document = vectors()
        shipped, taken = document["vectors"][0]["id"], document["sequences"][0]["id"]
        # (entry list, id, whether the runner itself must accept it; None leaves that to the runner)
        probes = [("vectors", shipped, True), ("sequences", taken, True),
                  ("vectors", "A.b_c-9", None), ("vectors", "x" * 128, None), ("vectors", "x" * 129, None),
                  ("vectors", "-lead", None), ("vectors", ".lead", None), ("vectors", "a/b", None),
                  ("vectors", "a#1", None), ("vectors", "向量-1", None),
                  ("vectors", "bad id", False), ("vectors", "line\nid", False), ("vectors", " lead", False),
                  ("vectors", "", False), ("vectors", 7, False), ("vectors", None, False), ("vectors", taken, False),
                  ("sequences", "bad id", False)]
        for place, vector_id, runner_accepts in probes:
            with self.subTest(place=place, vector_id=vector_id):
                check, runner = self.verdicts(place, vector_id)
                if runner_accepts is not None:
                    self.assertEqual(runner, runner_accepts)
                self.assertEqual(check, runner)


class BoundaryTests(unittest.TestCase):
    def test_the_reference_imports_only_pure_standard_modules(self):
        tree = ast.parse((HERE / "author_gate.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, {"copy", "datetime", "hashlib", "json", "re", "sys", "unicodedata"})

    def run_cli(self, *args):
        return run_child("-B", str(HERE / "author_gate.py"), *args)

    def test_cli_checks_every_vector_and_reports_mismatches(self):
        labels = launch_labels(vectors())
        result = self.run_cli(str(VECTORS))
        lines = result.stdout.splitlines()
        self.assertEqual(result.returncode, 0, [line for line in lines if not line.startswith("通过 ")] + [result.stderr])
        self.assertEqual(lines[:-1], ["通过 " + label for label in labels])
        self.assertIn("共 %d 条" % len(labels), lines[-1])
        self.assertIn("不符 0 条", lines[-1])
        with tempfile.TemporaryDirectory(prefix="author-gate-") as temp:
            document = vectors()
            document["vectors"][0]["expect"]["allowed"] = False
            wrong = Path(temp) / "wrong.json"
            wrong.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            result = self.run_cli(str(wrong))
            self.assertEqual(result.returncode, 1)
            self.assertIn("不符 " + document["vectors"][0]["id"] + "：allowed", result.stdout.splitlines())
            broken = Path(temp) / "broken.json"
            broken.write_text('{"format": "author-gate-vectors/1", "format": 1}', encoding="utf-8")
            result = self.run_cli(str(broken))
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("format", result.stderr)
        self.assertEqual(self.run_cli().returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
