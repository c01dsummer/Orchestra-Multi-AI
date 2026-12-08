#!/usr/bin/env python3
"""作者启动门禁契约 author-launch/v2 的标准库参考判定：纯计算，不是执行器，也不是强制门禁。

本模块只按调用方给出的 policy、snapshot、request 计算启动判定、许可记录、拒绝审计记录与交付证据，
不读写来源、不加锁、不落盘、不调用模型或网络。命令行入口只读取指定的虚构向量文件并逐条核对。
强制点在使用者自备的私有执行器：由它读取来源、持锁重算并落盘，语义见 routing/AUTHOR-GATE.md。
"""

import copy
import datetime as dt
import hashlib
import json
import re
import sys
import unicodedata


POLICY = "author-launch/v2"
VECTORS_FORMAT = "author-gate-vectors/1"
HUMAN = "human"
ROLES = ("code", "other", "review")
PURPOSES = ("probe", "status", "work")
NONE, LOCKED, CONFLICT, UNKNOWN = "none", "locked", "conflict", "unknown"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)
DENIED = "AUTHOR-LAUNCH-DENIED"
# Primary code -> the approval a person would have to give (None: no approval can lift it).
MISSING_APPROVAL = {
    "AUTHOR-FAMILY-PREFLIGHT": None, "AUTHOR-FAMILY-UNPROVABLE": None,
    "AUTHOR-LOCK-CONFLICT": "writer_lock_reconciliation", "AUTHOR-LOCK-UNKNOWN": "writer_lock_registration",
    "AUTHOR-LOCK-MISMATCH": "lock_exception", "AUTHOR-LAUNCH-DUAL-EXISTING": "second_family_exception",
    "AUTHOR-LAUNCH-SECOND-FAMILY": "second_family_exception"}
# What the wrapper could not read or take; each refuses with its code (an audit write failure still refuses).
UNAVAILABLE = {"registry": "AUTHOR-SOURCE-REGISTRY-READ", "runs": "AUTHOR-SOURCE-LEDGER-READ",
               "permits": "AUTHOR-PERMIT-READ", "launch_lock": "AUTHOR-LOCK-BUSY",
               "exceptions": "AUTHOR-EXCEPTION-SOURCE", "permit_write": "AUTHOR-PERMIT-WRITE",
               "refusal_audit": None}
PERMIT_FIELDS = ("type", "permit_id", "run_id", "work_id", "linked_ids_sha256", "authors_before", "lock_before",
                 "family", "role", "risk", "auth_resolved", "model", "policy", "exception_id", "entry", "issued_at")
VOID_FIELDS = ("type", "permit_id", "run_id", "work_id", "reason", "entry", "voided_at")
REFUSAL_FIELDS = ("ts", "entry", "run_id", "work_id", "engine", "role", "risk", "linked_ids", "authors_before",
                  "lock_before", "code", "codes", "exception_id")
APPROVAL_FIELDS = ("approval_id", "work_id", "linked_ids_sha256", "existing_families", "lock_family", "new_family",
                   "role", "purpose", "input_sha256", "not_before", "expires_at", "max_uses", "approval_source",
                   "approval_digest", "verified_by", "acknowledges", "lock_exception")
ACKNOWLEDGES = ("dual_author_blocks_model_review", "second_family_becomes_author")
POLICY_FIELDS = ("version", "families", "high_risk_pair", "writer_lock_scope", "model_families",
                 "harness_families", "default_harness", "ack_required", "reviewers", "probe")
PROBE_POLICY_FIELDS = ("task_markers", "instruction_files", "input_sha256")
# What a sequence's {"void": ...} shorthand must name, and the documented fields a step may state over the defaults.
VOID_SHORTHAND, VOID_OVERRIDES = ("permit_id", "work_id"), ("run_id", "reason", "entry", "voided_at")
REQUEST_DEFAULTS = {"risk": None, "model": None, "harness": None, "agent": None, "today": None, "ack": None,
                    "probe": False, "purpose": None, "task": "", "business_input": False, "cwd": None,
                    "home": None, "exception_id": None, "input_sha256": None, "now": None, "run_id": None,
                    "auth_resolved": None}
SNAPSHOT_DEFAULTS = {"registry": {}, "log_registry": {}, "runs": [], "permits": [], "adhoc": {},
                     "exceptions": None, "unavailable": []}
REGISTRY_FIELDS = ("high_risk", "parents", "authors", "writer_locks")
CWD_FIELDS = ("absolute", "real_directory", "owned_by_caller", "mode", "empty", "names_on_path")
HOME_FIELDS = ("instruction_files_present", "entry_masks_home")
DEFAULT_AT = "2026-01-02T00:00:00+00:00"
# A time with its zone (contract section 2), the one spelling of issued_at, voided_at, now, not_before and expires_at:
# a complete date (calendar, or week date with its day), T or one space, the clock to the hour, minute or second (only
# the second takes a decimal fraction, after a point or a comma), then Z or an offset in hours and minutes. Date, clock
# and offset are each extended or basic, consistently within the part. ASCII digits; T, W and Z upper case.
INSTANT = re.compile(r"""
    (?P<year>[0-9]{4})
    (?: (?P<dash>-?) (?P<month>[0-9]{2}) (?P=dash) (?P<day>[0-9]{2})               # 2026-01-02, 20260102
      | (?P<week_dash>-?) W (?P<week>[0-9]{2}) (?P=week_dash) (?P<weekday>[1-7]) )  # 2026-W01-5, 2026W015
    [T\x20]
    (?P<hour>[0-9]{2})
    (?: (?P<colon>:?) (?P<minute>[0-9]{2})                                          # 08:00, 0800
        (?: (?P=colon) (?P<second>[0-9]{2}) (?: [.,] (?P<fraction>[0-9]+) )? )? )?  # 08:00:00.5, 080000,5
    (?: Z | (?P<sign>[+-]) (?P<offset_hour>[01][0-9]|2[0-3]) (?: :? (?P<offset_minute>[0-5][0-9]) )? )
    """, re.ASCII | re.VERBOSE)


class _Refusal(Exception):
    def __init__(self, codes, reason=None):
        super().__init__(codes[0])
        self.codes, self.reason = list(codes), reason


def _deny(reason):
    raise _Refusal([DENIED], reason)


def _name(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def _strings(value, allow_empty=False):
    return (isinstance(value, list) and (allow_empty or bool(value))
            and all(isinstance(item, str) and item for item in value))


def _known_families(value):
    """Whether VALUE is a family list as the managed policy holds one: usable names, distinct, never human."""
    return (isinstance(value, (list, tuple)) and bool(value) and all(_name(f) for f in value)
            and HUMAN not in value and len(value) == len(set(value)))


# ---- managed policy -------------------------------------------------------------------------------------------
def _policy(policy):
    """The managed policy, or AUTHOR-POLICY: every field present, nothing extra, every name known."""
    try:
        if not isinstance(policy, dict) or set(policy) != set(POLICY_FIELDS):
            raise ValueError()
        families, pair = policy["families"], policy["high_risk_pair"]
        probe = policy["probe"]
        valid = (
            policy["version"] == POLICY
            and isinstance(families, list) and _known_families(families)
            and isinstance(pair, list) and len(pair) == 2 and len(set(pair)) == 2 and set(pair) <= set(families)
            and policy["writer_lock_scope"] in ("all", "high")
            and all(isinstance(policy[key], dict) and all(isinstance(k, str) and k for k in policy[key])
                    for key in ("model_families", "harness_families", "default_harness", "reviewers"))
            and set(policy["model_families"].values()) <= set(families)
            and set(policy["harness_families"].values()) <= set(families)
            and set(policy["default_harness"]) <= set(families)
            and all(isinstance(v, str) and v for v in policy["default_harness"].values())
            and set(policy["reviewers"]) <= set(families)
            and all(_strings(v) and set(v) <= set(families) and author not in v
                    for author, v in policy["reviewers"].items())
            and type(policy["ack_required"]) is bool
            and isinstance(probe, dict) and set(probe) == set(PROBE_POLICY_FIELDS)
            and _strings(probe["task_markers"]) and _strings(probe["instruction_files"])
            and not any("/" in name for name in probe["instruction_files"])
            and isinstance(probe["input_sha256"], str) and DIGEST.fullmatch(probe["input_sha256"]) is not None)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise _Refusal(["AUTHOR-POLICY"])
    return policy


# ---- request and snapshot shapes ------------------------------------------------------------------------------
def _request(request, policy):
    required = {"engine", "role", "work_id"}
    if (not isinstance(request, dict) or not required <= set(request)
            or set(request) - required - set(REQUEST_DEFAULTS)):
        _deny("request")
    merged = {**REQUEST_DEFAULTS, **request}
    optional = ("risk", "model", "harness", "agent", "today", "ack", "purpose", "exception_id", "input_sha256",
                "now", "run_id", "auth_resolved")
    if (merged["engine"] not in policy["families"] or merged["role"] not in ROLES or not _name(merged["work_id"])
            or any(merged[key] is not None and not isinstance(merged[key], str) for key in optional)
            or type(merged["probe"]) is not bool or type(merged["business_input"]) is not bool
            or not isinstance(merged["task"], str)
            or any(merged[key] is not None and not isinstance(merged[key], dict) for key in ("cwd", "home"))):
        _deny("request")
    return merged


def _snapshot(snapshot):
    if not isinstance(snapshot, dict) or set(snapshot) - set(SNAPSHOT_DEFAULTS):
        _deny("snapshot")
    merged = {**SNAPSHOT_DEFAULTS, **snapshot}
    unavailable, adhoc = merged["unavailable"], merged["adhoc"]
    if (not isinstance(unavailable, list)
            or any(not isinstance(item, str) or item not in UNAVAILABLE for item in unavailable)
            or not isinstance(adhoc, dict)
            or any(not _name(key) or not isinstance(value, dict) or set(value) != {"day", "agent"}
                   or not all(isinstance(v, str) and v for v in value.values()) for key, value in adhoc.items())):
        _deny("snapshot")
    return merged


# ---- probe purpose and isolation ------------------------------------------------------------------------------
def _label(text):
    return " ".join(re.sub(r"[\s_\-./:]+", " ", unicodedata.normalize("NFKC", text or "").casefold()).split())


def task_marked(task, markers):
    """Whether a task label reads as a probe or status check. Labels only; the prompt is never scanned."""
    label = _label(task)
    for marker in map(_label, markers):
        if not marker:
            continue
        if marker.isascii():
            if re.search(r"(?<![a-z0-9])" + re.escape(marker) + r"(?![a-z0-9])", label):
                return True
        elif marker in label:
            return True
    return False


def _purpose(request, markers):
    probe, purpose = request["probe"], request["purpose"]
    if purpose and purpose not in PURPOSES:
        raise _Refusal(["PROBE-PURPOSE-CONFLICT"], "purpose-value")
    if probe and purpose == "work":
        raise _Refusal(["PROBE-PURPOSE-CONFLICT"], "probe-with-work")
    if not probe and purpose in ("probe", "status"):
        raise _Refusal(["PROBE-PURPOSE-CONFLICT"], "purpose-without-probe")
    if not probe and not purpose and task_marked(request["task"], markers):
        raise _Refusal(["PROBE-PURPOSE-AMBIGUOUS"])
    return purpose or ("probe" if probe else "work")


def _probe_cwd(cwd, names):
    """None: the runner makes its own empty 0700 directory. Otherwise the caller's observation must prove it."""
    if cwd is None:
        return
    refuse = lambda why: _Refusal(["PROBE-ISOLATION-CWD"], why)
    if (set(cwd) != set(CWD_FIELDS) or not isinstance(cwd["mode"], str)
            or not all(type(cwd[key]) is bool for key in ("absolute", "real_directory", "owned_by_caller", "empty"))
            or not _strings(cwd["names_on_path"], allow_empty=True)):
        raise refuse("observation")
    if not cwd["absolute"]:
        raise refuse("absolute")
    if not cwd["real_directory"]:
        raise refuse("real-directory")
    if not cwd["owned_by_caller"] or cwd["mode"] != "0700":
        raise refuse("owner-mode")
    if not cwd["empty"]:
        raise refuse("empty")
    if set(cwd["names_on_path"]) & set(names):
        raise refuse("instruction-file")


def _probe_home(home):
    """User-level instruction files must be absent or provably masked on this entry; no observation, no proof."""
    if (not isinstance(home, dict) or set(home) != set(HOME_FIELDS)
            or not all(type(home[key]) is bool for key in HOME_FIELDS)):
        raise _Refusal(["PROBE-ISOLATION-UNVERIFIED"], "observation")
    if home["instruction_files_present"] and not home["entry_masks_home"]:
        raise _Refusal(["PROBE-ISOLATION-UNVERIFIED"])


# ---- sources of one snapshot ----------------------------------------------------------------------------------
def linked_ids(work_id, relations):
    """WORK_ID and every task the relations link to it, in either direction and over any number of hops."""
    ids = {work_id}
    while True:
        before = set(ids)
        for endpoints, _ in relations:
            if ids & endpoints:
                ids |= endpoints
        if ids == before:
            return ids


def _registries(snapshot):
    """[(document, trusted)]: the log directory's registry is never trusted; the managed one is."""
    registries = [(snapshot["log_registry"], False), (snapshot["registry"], True)]
    for document, _ in registries:
        if (not isinstance(document, dict) or set(document) - set(REGISTRY_FIELDS)
                or not isinstance(document.get("high_risk", []), list)
                or not all(isinstance(item, str) for item in document.get("high_risk", []))
                or not all(isinstance(document.get(key, {}), dict) for key in ("parents", "authors", "writer_locks"))):
            raise _Refusal(["AUTHOR-SOURCE-REGISTRY-FORMAT"])
    return registries


def _relations(registries):
    relations = []
    for document, _ in registries:
        for child, related in document.get("parents", {}).items():
            related = [related] if isinstance(related, str) else related
            tokens = [child] + (list(related) if isinstance(related, (list, dict)) else [])
            relations.append(({t for t in tokens if _name(t)},
                              not isinstance(related, list) or not all(_name(t) for t in tokens)))
    return relations


def _valid_permit(record, families=None):
    """A well-formed permit line (a dict) of one of FAMILIES, or of any usable family name when FAMILIES is None (a
    delivery check whose caller knows no family set); the launch and the delivery check read it alike. A line issued
    before run ids were required is well formed too, so the launch keeps counting it as an author."""
    # FAMILIES is a tuple: membership never hashes an untrusted value.
    keys = set(record)
    return (record.get("type") == "permit"
            and {"type", "permit_id", "work_id", "family", "role", "exception_id"} <= keys <= set(PERMIT_FIELDS)
            and _name(record["permit_id"]) and _name(record["work_id"])
            and (_name(record["family"]) if families is None else record["family"] in families)
            and record["role"] in ROLES and (record["exception_id"] is None or _name(record["exception_id"])))


def _valid_void(record):
    """A complete void line (a dict): every field of section 8 and nothing else, usable ids, reason never_started, a
    single-line entry label and a time with its zone. The launch and the delivery check read it alike; any other
    void is a damaged line and voids nothing."""
    return (record.get("type") == "void" and set(record) == set(VOID_FIELDS)
            and all(_name(record[key]) for key in ("permit_id", "run_id", "work_id"))
            and record["reason"] == "never_started" and _single_line(record["entry"])
            and _instant(record["voided_at"]) is not None)


def _valid_record(record, families):
    return isinstance(record, dict) and (_valid_permit(record, families) or _valid_void(record))


def _releases(void, permit):
    """Whether a complete VOID listed after PERMIT (same id) releases it: only the permit's own task and its own run.
    A permit naming no usable run id (one issued before run ids were required) is never released: no run is guessed."""
    return (void["work_id"] == permit["work_id"] and _name(permit.get("run_id"))
            and void["run_id"] == permit["run_id"])


def active_permits(records):
    """Permits not voided; a void counts only for a permit recorded before it, and only when it releases it."""
    permits, voided = {}, set()
    for record in records:
        if record["type"] == "permit":
            permits.setdefault(record["permit_id"], record)
        elif record["permit_id"] in permits and _releases(record, permits[record["permit_id"]]):
            voided.add(record["permit_id"])
    return [permit for key, permit in permits.items() if key not in voided]


def _authors(ids, registries, runs, permits):
    """The authors of IDS: REGISTRIES' entries, every non-review run (failed, empty and timed-out alike) and every
    non-review permit of PERMITS (the active ones)."""
    authors = set()
    for document, _ in registries:
        for wid in ids:
            authors.update(document.get("authors", {}).get(wid, []))
    for row in runs:
        if _name(row.get("work_id")) and row["work_id"] in ids and row.get("role") != "review":
            authors.add(row["engine"])
            authors.update(row.get("actual_engine_families") or [])
    for permit in permits:
        if permit["work_id"] in ids and permit["role"] != "review":
            authors.add(permit["family"])
    return frozenset(authors)


def _view(request, snapshot, policy, warnings):
    """(ids, authors, registered writer locks, trusted evidence, registries) of the linked task set; every ledger line
    is a dict. The trusted evidence is what alone may let the original writer resume (launch_decision)."""
    families = tuple(policy["families"])
    unavailable = snapshot["unavailable"]
    if "launch_lock" in unavailable:
        raise _Refusal([UNAVAILABLE["launch_lock"]])
    if "registry" in unavailable:
        raise _Refusal([UNAVAILABLE["registry"]])
    registries = _registries(snapshot)
    relations = _relations(registries)
    ids = linked_ids(request["work_id"], relations)
    if any(invalid and ids & endpoints for endpoints, invalid in relations):
        raise _Refusal(["AUTHOR-SOURCE-RELATIONS"])
    if any(invalid for _, invalid in relations):
        warnings.append("relations-outside-set-skipped")
    for document, trusted in registries:
        for wid, values in document.get("authors", {}).items():
            if wid in ids and (not isinstance(values, list) or any(v not in (*families, HUMAN) for v in values)):
                raise _Refusal(["AUTHOR-SOURCE-REGISTRY-ENTRY"])
        # A writer lock is trusted only from the managed registry, as a human author is, and names one engine.
        for wid, family in document.get("writer_locks", {}).items():
            if wid in ids and (not trusted or family not in families):
                raise _Refusal(["AUTHOR-SOURCE-REGISTRY-ENTRY"])
    if "runs" in unavailable:
        raise _Refusal([UNAVAILABLE["runs"]])
    runs = snapshot["runs"]
    if not isinstance(runs, list) or not all(isinstance(row, dict) for row in runs):
        raise _Refusal(["AUTHOR-SOURCE-LEDGER-FORMAT"])
    for row in runs:
        if not _name(row.get("work_id")):
            warnings.append("run-row-without-task-skipped")
        elif row["work_id"] in ids and row.get("role") != "review":
            actual = row.get("actual_engine_families")
            actual = [] if actual is None else actual
            if (row.get("engine") not in families or not isinstance(actual, list)
                    or any(family not in families for family in actual)):
                raise _Refusal(["AUTHOR-SOURCE-LEDGER-ENTRY"])
    if "permits" in unavailable:
        raise _Refusal([UNAVAILABLE["permits"]])
    if not isinstance(snapshot["permits"], list):
        raise _Refusal(["AUTHOR-PERMIT-FORMAT"])
    records = []
    for record in snapshot["permits"]:
        if _valid_record(record, families):
            records.append(record)
        elif not isinstance(record, dict) or (_name(record.get("work_id")) and record["work_id"] in ids):
            raise _Refusal(["AUTHOR-PERMIT-FORMAT"])
        else:
            warnings.append("permit-record-outside-set-skipped")
    # One permit id names one permit, and a void the permit of its own task recorded before it. A collision that
    # touches the linked set is a corrupt ledger, refused before any author is counted; one outside it is skipped.
    # A void of the permit's own task that names another run (or a permit naming no run) is no collision: it
    # releases nothing, so the permit still counts (active_permits).
    first = {}
    for record in records:
        earlier = first.get(record["permit_id"])
        if record["type"] == "permit":
            first.setdefault(record["permit_id"], record)
        if earlier is not None and (record["type"] == "permit" or earlier["work_id"] != record["work_id"]):
            if {earlier["work_id"], record["work_id"]} & ids:
                raise _Refusal(["AUTHOR-PERMIT-FORMAT"])
            warnings.append("permit-record-outside-set-skipped")
    # Authors: registries, every non-review run (failed, empty and timed-out alike) and every permit not voided.
    if any(HUMAN in document.get("authors", {}).get(wid, []) for document, trusted in registries if not trusted
           for wid in ids):
        _deny("human-author-untrusted")
    permits = active_permits(records)
    authors = _authors(ids, registries, runs, permits)
    registered = {wid: family for wid, family in registries[1][0].get("writer_locks", {}).items() if wid in ids}
    # Trusted evidence of this very task: the tasks the managed registry's own parents link to it, the writer locks
    # it registers on them, and the authors it, the runs and the permits record on them. A link or an author only the
    # log registry states still counts above, where it can only refuse.
    managed = [entry for entry in registries if entry[1]]
    trusted_ids = linked_ids(request["work_id"], _relations(managed))
    trusted = (frozenset(registered[wid] for wid in trusted_ids if wid in registered),
               _authors(trusted_ids, managed, runs, permits))
    return ids, authors, registered, trusted, registries


def _risk(request, ids, registries, policy):
    # Only the managed registry classifies risk; the log directory's may add relations and engine authors, no more.
    registered = ids & {wid for document, trusted in registries if trusted for wid in document.get("high_risk", [])}
    risk = request["risk"]
    # A review must state its risk: omitted, null and empty alike read as missing.
    if request["role"] == "review" and not risk:
        _deny("risk-required")
    # A stated value, the empty string included, is checked before the managed registry raises it: high risk never
    # hides an invalid one. Only an omitted (null) risk is left to the managed registry and the normal default.
    if risk is not None and risk not in ("normal", "high"):
        _deny("risk-invalid")
    if registered:
        if risk == "normal":
            _deny("risk-conflict")
        risk = "high"
    risk = risk or "normal"
    if request["role"] == "review" and risk == "high" and request["engine"] not in policy["high_risk_pair"]:
        _deny("review-high-risk-family")
    return risk


# ---- the pure decision ----------------------------------------------------------------------------------------
def model_family(model, policy):
    """The family of a resolved model name from the managed table; None when unresolved or not in the table."""
    return policy["model_families"].get(model) if model else None


def writer_lock(authors, registered):
    """(state, family): the registered lock, else the single engine family of the authors, none, or unknown."""
    values = set(registered.values())
    if len(values) > 1:
        return CONFLICT, None
    if values:
        return LOCKED, values.pop()
    engines = set(authors) - {HUMAN}
    if not engines:
        return NONE, None
    if len(engines) == 1:
        return LOCKED, next(iter(engines))
    return UNKNOWN, None


def launch_decision(engine, role, risk, model, harness, authors, registered, policy, exception=None, trusted=None):
    """{allowed, codes, lock}: every violated rule in order, the first one reported. A review takes no lock and
    adds no author; only its family is checked here, and the review gate decides the rest. A declaration (ack)
    is never an input here. REGISTERED holds only the managed registry's writer locks of the linked set, never a
    derived or untrusted one. TRUSTED is (registered lock families, authors) of the tasks the managed registry's own
    parents link to this one; None is no trusted evidence, and then no original writer resumes."""
    authors = frozenset(authors)
    lock = writer_lock(authors, registered)
    resolved = model_family(model, policy)
    families = {engine} | ({resolved} if resolved else set())
    codes = []
    if len(families) > 1:
        codes.append("AUTHOR-FAMILY-PREFLIGHT")
    harness = harness or policy["default_harness"].get(engine)
    if risk == "high" and model and resolved is None and policy["harness_families"].get(harness) != engine:
        codes.append("AUTHOR-FAMILY-UNPROVABLE")
    if role == "review":
        return {"allowed": not codes, "codes": codes, "lock": lock}
    state, family = lock if policy["writer_lock_scope"] == "all" or risk == "high" else (NONE, None)
    if state == CONFLICT:
        codes.append("AUTHOR-LOCK-CONFLICT")
    elif state == UNKNOWN:
        codes.append("AUTHOR-LOCK-UNKNOWN")
    elif state == LOCKED and engine != family and not (exception and exception["lock_exception"]):
        codes.append("AUTHOR-LOCK-MISMATCH")
    pair = set(policy["high_risk_pair"])
    # Once both pair families wrote, only the original writer may resume, and only on trusted evidence of this task:
    # one registered writer for the whole linked set, registered on a task the managed parents link to this one, a
    # pair family recorded there as an author, and this launch that family alone. A link or author only the log
    # registry states may add a refusal, never this admission. The other family cannot take over this way; no author
    # becomes a reviewer.
    locks, writers = trusted or (frozenset(), frozenset())
    resumes = (set(registered.values()) == {engine} and engine in locks and families == {engine}
               and engine in pair & writers)
    if risk == "high" and pair <= (authors | families) and not exception:
        if not pair <= authors:
            codes.append("AUTHOR-LAUNCH-SECOND-FAMILY")
        elif not resumes:
            codes.append("AUTHOR-LAUNCH-DUAL-EXISTING")
    return {"allowed": not codes, "codes": codes, "lock": lock}


# ---- canonical JSON -------------------------------------------------------------------------------------------
def _string_keys(value):
    """Whether every object key in VALUE is a string. JSON would write any other key as a string: the bytes would name
    another value, and an object keyed by numbers would not even sort as its own line read back does."""
    if isinstance(value, dict):
        return all(isinstance(key, str) and _string_keys(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return all(_string_keys(item) for item in value)
    return True


def _canonical(value):
    """VALUE's canonical JSON as UTF-8 bytes (contract section 8): keys sorted, no whitespace, non-ASCII kept. Strict
    JSON only: a key that is not a string, a number JSON has no form for (NaN, an infinity), a type outside JSON or a
    string UTF-8 cannot carry (a lone surrogate) raises TypeError or ValueError (RecursionError when nested past the
    limit), never coerced into the bytes of some other value. A JSON value keeps the bytes it always had."""
    if not _string_keys(value):
        raise TypeError("keys must be strings")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _representable(value):
    try:
        _canonical(value)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


# ---- managed exceptions ---------------------------------------------------------------------------------------
def linked_ids_sha256(ids):
    """The digest a permit and an exception approval name the linked task set by: the ids sorted, as a JSON array in
    its default spelling (ASCII escapes, ", " between items), bytes kept as they were. The ids must be strict JSON as a
    permit is (_canonical); any other value raises instead of having a digest."""
    ids = sorted(ids)
    _canonical(ids)
    return hashlib.sha256(json.dumps(ids).encode()).hexdigest()


def _instant(value):
    """The instant a time with its zone names, an aware datetime, or None: VALUE must be spelled as INSTANT and name a
    real date, clock time and offset. Issuance, delivery, voids and exception windows all read times here, alike on
    every supported Python: the instant is built from the captured numbers by date, date.fromisocalendar, timezone and
    datetime, never by datetime.fromisoformat, whose accepted spellings differ between 3.10, 3.11 and 3.12. The
    fraction keeps the microsecond precision the standard library read times at: its first six digits, padded with
    zeros when shorter, never rounded, so a stored time with a longer fraction names the instant it did before. VALUE
    itself, as recorded and digested, is never changed."""
    match = INSTANT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    number = lambda group: int(match[group] or 0)
    offset = dt.timedelta(hours=number("offset_hour"), minutes=number("offset_minute"))
    microsecond = int((match["fraction"] or "").ljust(6, "0")[:6])
    try:
        day = (dt.date.fromisocalendar(number("year"), number("week"), number("weekday")) if match["week"]
               else dt.date(number("year"), number("month"), number("day")))
        return dt.datetime(day.year, day.month, day.day, number("hour"), number("minute"), number("second"),
                           microsecond, tzinfo=dt.timezone(-offset if match["sign"] == "-" else offset))
    except (OverflowError, ValueError):
        return None


def _single_line(value):
    return isinstance(value, str) and value.strip() != "" and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def valid_approval(item, families):
    """One approval names one launch exactly: no field missing or extra, no wildcard, no generic value."""
    if not isinstance(item, dict) or set(item) != set(APPROVAL_FIELDS):
        return False
    existing = item["existing_families"]
    begin, end = _instant(item["not_before"]), _instant(item["expires_at"])
    return bool(_name(item["approval_id"]) and _name(item["work_id"])
                and all(isinstance(item[k], str) and DIGEST.fullmatch(item[k])
                        for k in ("linked_ids_sha256", "input_sha256", "approval_digest"))
                and isinstance(existing, list) and all(f in (*families, HUMAN) for f in existing)
                and existing == sorted(set(existing))
                and (item["lock_family"] is None or item["lock_family"] in families)
                and item["new_family"] in families and item["role"] in ("code", "other") and item["purpose"] == "work"
                and begin is not None and end is not None and begin < end
                and type(item["max_uses"]) is int and item["max_uses"] == 1
                and _single_line(item["approval_source"]) and _single_line(item["verified_by"])
                and isinstance(item["acknowledges"], list) and all(isinstance(a, str) for a in item["acknowledges"])
                and sorted(item["acknowledges"]) == list(ACKNOWLEDGES)
                and type(item["lock_exception"]) is bool)


def valid_exceptions(document, families):
    """The whole managed document: {version 1, approvals, revoked}, every approval valid and every id unique."""
    if not isinstance(document, dict) or set(document) != {"version", "approvals", "revoked"}:
        return False
    approvals, revoked = document["approvals"], document["revoked"]
    if (type(document["version"]) is not int or document["version"] != 1 or not isinstance(approvals, list)
            or not isinstance(revoked, list)):
        return False
    ids = [item.get("approval_id") if isinstance(item, dict) else None for item in approvals]
    return (all(valid_approval(item, families) for item in approvals) and len(ids) == len(set(ids))
            and all(_name(i) for i in revoked) and len(revoked) == len(set(revoked)))


def _exception(request, snapshot, policy, ids, authors, lock, purpose, stage):
    """(verified, None) when the managed approval is exactly this launch, else (None, code). The early check
    has no prompt yet; the permit check always compares the approved input digest. Any ledger line naming the
    approval consumed it: a permit voided or not, on any task, or a line whose task cannot be read. Only this
    approval is refused for it; the launch skips such a line like any other damaged line outside the set."""
    approval_id = request["exception_id"]
    if not _name(approval_id):
        return None, "AUTHOR-EXCEPTION-FORMAT"
    document = snapshot["exceptions"]
    if "exceptions" in snapshot["unavailable"] or document is None:
        return None, "AUTHOR-EXCEPTION-SOURCE"
    if not valid_exceptions(document, policy["families"]):
        return None, "AUTHOR-EXCEPTION-FORMAT"
    approval = next((item for item in document["approvals"] if item["approval_id"] == approval_id), None)
    if approval is None:
        return None, "AUTHOR-EXCEPTION-NOT-FOUND"
    if approval_id in document["revoked"]:
        return None, "AUTHOR-EXCEPTION-REVOKED"
    at = _instant(request["now"])
    if at is None or not _instant(approval["not_before"]) <= at < _instant(approval["expires_at"]):
        return None, "AUTHOR-EXCEPTION-EXPIRED"
    if sum(r.get("exception_id") == approval_id for r in snapshot["permits"]) >= approval["max_uses"]:
        return None, "AUTHOR-EXCEPTION-CONSUMED"
    if approval["input_sha256"] == policy["probe"]["input_sha256"] or purpose != "work":
        return None, "AUTHOR-EXCEPTION-PROBE"
    if (approval["work_id"] != request["work_id"] or approval["new_family"] != request["engine"]
            or approval["role"] != request["role"] or approval["purpose"] != purpose):
        return None, "AUTHOR-EXCEPTION-MISMATCH"
    state, family = lock
    if (state not in (NONE, LOCKED) or approval["lock_family"] != (family if state == LOCKED else None)
            or approval["linked_ids_sha256"] != linked_ids_sha256(ids)
            or approval["existing_families"] != sorted(authors)):
        return None, "AUTHOR-EXCEPTION-SCOPE"
    if stage == "permit" and request["input_sha256"] != approval["input_sha256"]:
        return None, "AUTHOR-EXCEPTION-INPUT"
    return {"approval_id": approval_id, "lock_exception": approval["lock_exception"]}, None


# ---- one launch -----------------------------------------------------------------------------------------------
def evaluate(request, snapshot, policy, stage="early"):
    """The decision of one launch over one snapshot; the inputs are never modified.

    STAGE is early (no permit, an exception's input digest not compared yet) or permit (the authoritative check
    a permit is written after). Every refusal is fail-closed and carries its fixed code(s)."""
    if stage not in ("early", "permit"):
        raise ValueError("stage")
    facts = {"work_id": None, "engine": None, "role": None, "risk": None, "linked_ids": None,
             "authors_before": None, "lock_before": None}
    warnings, state = [], {"purpose": None, "exception_id": None}

    def result(allowed, codes, reason=None, affects_lock=False):
        return {"allowed": allowed, "code": codes[0] if codes else None, "codes": list(codes), "reason": reason,
                "missing_approval": MISSING_APPROVAL.get(codes[0]) if codes else None,
                "purpose": state["purpose"], "affects_lock": affects_lock, "exception_id": state["exception_id"],
                **facts, "warnings": warnings}

    try:
        policy = _policy(copy.deepcopy(policy))
        request = _request(copy.deepcopy(request), policy)
        facts.update(work_id=request["work_id"], engine=request["engine"], role=request["role"])
        snapshot = _snapshot(copy.deepcopy(snapshot))
        if request["probe"] and request["business_input"]:
            raise _Refusal(["PROBE-INPUT"])
        state["purpose"] = purpose = _purpose(request, policy["probe"]["task_markers"])
        if request["exception_id"] and request["probe"]:
            raise _Refusal(["AUTHOR-EXCEPTION-PROBE"])
        if request["exception_id"] and request["role"] == "review":
            raise _Refusal(["AUTHOR-EXCEPTION-MISMATCH"])
        if request["role"] == "review":
            if request["probe"]:
                raise _Refusal(["PROBE-IDENTITY"])
            if request["ack"]:
                _deny("review-ack")
        ids, authors, registered, trusted, registries = _view(request, snapshot, policy, warnings)
        lock = writer_lock(authors, registered)
        facts.update(linked_ids=sorted(ids), authors_before=sorted(authors),
                     lock_before={"state": lock[0], "family": lock[1]})
        facts["risk"] = risk = _risk(request, ids, registries, policy)
        decide = lambda exception=None: launch_decision(
            request["engine"], request["role"], risk, request["model"], request["harness"], authors, registered,
            policy, exception, trusted)
        if request["role"] == "review":
            # The resolved model must be the engine's family before the review gate can judge that family; then
            # the review gate under the same snapshot: no author may review, nor a family the authors do not allow.
            decision = decide()
            if not decision["allowed"]:
                raise _Refusal(decision["codes"])
            if request["engine"] in authors:
                _deny("review-author")
            if not authors:
                _deny("review-no-author")
            if any(request["engine"] not in policy["reviewers"].get(a, []) for a in authors - {HUMAN}):
                _deny("review-pairing")
            if stage == "permit" and "permit_write" in snapshot["unavailable"]:
                raise _Refusal([UNAVAILABLE["permit_write"]])
            return result(True, [])
        info = snapshot["adhoc"].get(request["work_id"])
        independent = (info is not None and info["day"] == request["today"]
                       and info["agent"] == request["agent"])
        linked_formal = any(wid not in snapshot["adhoc"] for wid in ids)
        if info is not None and not independent and not linked_formal:
            _deny("adhoc-identity")
        formal = not independent or linked_formal
        if independent and not formal and request["role"] != "other":
            _deny("adhoc-role")
        if request["probe"]:
            if request["role"] != "other" or formal:
                raise _Refusal(["PROBE-IDENTITY"])
            _probe_cwd(request["cwd"], policy["probe"]["instruction_files"])
            _probe_home(request["home"])
        exception = None
        if request["exception_id"]:
            exception, code = _exception(request, snapshot, policy, ids, authors, lock, purpose, stage)
            if code:
                raise _Refusal([code] + [c for c in decide()["codes"] if c != code])
        decision = decide(exception)
        if not decision["allowed"]:
            raise _Refusal(decision["codes"])
        expected = "%s:%s:%s" % (request["work_id"], request["engine"], request["role"])
        if policy["ack_required"] and (formal or request["ack"]) and request["ack"] != expected:
            _deny("ack")
        if stage == "permit" and "permit_write" in snapshot["unavailable"]:
            raise _Refusal([UNAVAILABLE["permit_write"]])
        state["exception_id"] = exception["approval_id"] if exception else None
        return result(True, [], affects_lock=True)
    except _Refusal as refusal:
        state["exception_id"] = None
        return result(False, refusal.codes, refusal.reason)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        # Anything the shape checks did not foresee still refuses: fail closed, never launch.
        state["exception_id"] = None
        return result(False, [DENIED], "unexpected")


# ---- records --------------------------------------------------------------------------------------------------
def permit_sha256(record):
    """The SHA-256 of a permit's canonical JSON (_canonical), alike at issuance and delivery. A record that is not
    strict JSON, or not UTF-8, raises TypeError or ValueError: it has no digest, never one over a lenient encoding."""
    return hashlib.sha256(_canonical(record)).hexdigest()


def refusal_record(request, result, at, entry):
    """The refusal audit record: identities, families and codes only, never a prompt or source content. Each field is
    representable as canonical JSON, so the line can always be written: a value the caller gave that is not (an entry
    or time with a lone surrogate, a non-finite number, a type outside JSON) is recorded as null, as a run id that is
    not a string already is; nothing is rewritten into another value."""
    request = request if isinstance(request, dict) else {}
    run_id, exception_id = request.get("run_id"), request.get("exception_id")
    record = {"ts": at, "entry": entry, "run_id": run_id if isinstance(run_id, str) else None,
              "work_id": result["work_id"], "engine": result["engine"], "role": result["role"],
              "risk": result["risk"], "linked_ids": result["linked_ids"], "authors_before": result["authors_before"],
              "lock_before": result["lock_before"], "code": result["code"], "codes": result["codes"],
              "exception_id": exception_id if isinstance(exception_id, str) else None}
    return {key: value if _representable(value) else None for key, value in record.items()}


def _unissuable(request, snapshot, permit_id, at, record):
    """(code, reason) when an admitted launch still cannot have this permit RECORD, else None: the line names the
    actual run by a usable id (the outer run, for an isolated entry), its proposed id is one no ledger line holds
    yet, damaged lines and voids included, so appending it cannot collide, its issuance time carries a zone, and,
    checked last, it has canonical JSON (_canonical): the one form it is written and digested in, issued and
    delivered alike. A value only the caller gives (entry, auth_resolved, model) may be what strict JSON as UTF-8
    cannot carry; such a line is never rewritten into one that can."""
    if not _name(request.get("run_id")):
        return DENIED, "run-id"
    if not _name(permit_id) or any(r.get("permit_id") == permit_id for r in snapshot.get("permits", [])):
        return "AUTHOR-PERMIT-WRITE", "permit-id"
    if _instant(at) is None:
        return "AUTHOR-PERMIT-WRITE", "issued-at"
    if not _representable(record):
        return "AUTHOR-PERMIT-WRITE", "encoding"
    return None


def issue_permit(request, snapshot, policy, permit_id, at=DEFAULT_AT, entry="host"):
    """The authoritative check as one pure step: {result, permit, permit_sha256, refusal, audit_written}.

    The permit-stage decision comes first; only then is the line itself checked (_unissuable), so no earlier
    code changes. AT is the issuance time, a time with its zone (INSTANT), recorded as given. A real wrapper does
    this under its global launch lock, appends the permit as one line and syncs it to disk before any model process
    starts. Here nothing is written; the caller decides what to keep."""
    result = evaluate(request, snapshot, policy, stage="permit")
    record = None
    if result["allowed"]:
        record = {"type": "permit", "permit_id": permit_id, "run_id": request.get("run_id"),
                  "work_id": result["work_id"], "linked_ids_sha256": linked_ids_sha256(result["linked_ids"]),
                  "authors_before": result["authors_before"], "lock_before": result["lock_before"],
                  "family": result["engine"], "role": result["role"], "risk": result["risk"],
                  "auth_resolved": request.get("auth_resolved"), "model": request.get("model") or None,
                  "policy": POLICY, "exception_id": result["exception_id"], "entry": entry, "issued_at": at}
    unissuable = _unissuable(request, snapshot, permit_id, at, record) if result["allowed"] else None
    if unissuable:
        # Refused at the last step: the facts stand, no approval is consumed and no lock is taken.
        code, reason = unissuable
        result = {**result, "allowed": False, "code": code, "codes": [code], "reason": reason,
                  "missing_approval": None, "affects_lock": False, "exception_id": None}
    if not result["allowed"]:
        unavailable = snapshot.get("unavailable", []) if isinstance(snapshot, dict) else []
        written = not (isinstance(unavailable, list) and "refusal_audit" in unavailable)
        return {"result": result, "permit": None, "permit_sha256": None,
                "refusal": refusal_record(request, result, at, entry), "audit_written": written}
    return {"result": result, "permit": record, "permit_sha256": permit_sha256(record), "refusal": None,
            "audit_written": None}


def _issued_v2(permit):
    """Whether a permit line is one issue_permit writes under the current policy: every field of section 8, nothing
    else, policy author-launch/v2, risk normal or high and an issuance time with its zone. The launch still counts
    older lines, whatever their risk and issued_at; only a v2 delivery needs this."""
    # Its linked-set digest has the SHA-256 shape too (64 lowercase hex); the launch never reads it.
    digest = permit.get("linked_ids_sha256")
    return (set(permit) == set(PERMIT_FIELDS) and permit["policy"] == POLICY
            and isinstance(digest, str) and DIGEST.fullmatch(digest) is not None
            and permit["risk"] in ("normal", "high") and _instant(permit["issued_at"]) is not None)


def permit_evidence(row, rows, records, require=False, outer_run_id=None, families=None):
    """(status, errors) of one run record's launch permit, for a delivery check.

    A v2 row names exactly one permit, by id and digest: a complete permit line issued under the current policy
    (_issued_v2), of the row's own task, family and role, and of the row's own run (or of OUTER_RUN_ID, the outer
    run an isolated entry signed for, once the caller has verified it). The row's run id must be usable: two missing
    ids never match. No other row may name the permit. Every line with its id is first read as at launch: a permit
    line of one of FAMILIES (the managed policy's families, when the caller has them; a line of another family is
    damaged, as at launch) or, without FAMILIES, of any usable family name, so uniqueness stays conservative. A
    damaged one is attributed to its task before anything is counted: skipped when its task is readable and another
    one, as the launch skips one outside its set; failed when of the row's or the permit's task, or of no readable
    task. No registry is read here, so any other task counts: damage on a linked one is the next launch's to refuse.
    Well-formed permit lines with the id are then unique across the whole ledger, whatever their task. A complete
    void after the permit releases it only as at launch, on its task and its run (and a released permit cannot stand
    behind a recorded run); such a void of another task is an id collision, and one of its task naming another run
    releases nothing but leaves the permit's run in doubt, so it fails as well. The actual families are the permit's
    one family. Older rows are legacy: reported, and failed only with REQUIRE."""
    if not isinstance(row, dict) or not isinstance(rows, list):
        return "invalid", ["run record unreadable"]
    if row.get("author_launch_policy") != POLICY:
        return "legacy", (["launch permit required: legacy row"] if require else [])
    permit_id = row.get("launch_permit_id")
    if not _name(permit_id):
        return "missing", ["launch permit missing"]
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        return "invalid", ["launch permit ledger unreadable"]
    if families is not None and not _known_families(families):
        return "invalid", ["known families unreadable"]
    known = None if families is None else tuple(families)
    naming = [(i, r) for i, r in enumerate(records) if r.get("permit_id") == permit_id]
    issued = [i for i, r in naming if _valid_permit(r, known)]
    # Task membership is a set of usable ids; a line's task is looked up only once it reads as one, so no untrusted
    # value is ever hashed.
    tasks = {records[i]["work_id"] for i in issued} | ({row["work_id"]} if _name(row.get("work_id")) else set())
    damaged = any(not _valid_permit(r, known) and not _valid_void(r)
                  and (not _name(r.get("work_id")) or r["work_id"] in tasks) for _, r in naming)
    if len(issued) != 1:
        if not issued and not damaged:
            return "missing", ["launch permit missing"]
        return "invalid", ((["launch permit not unique"] if issued else [])
                           + (["launch permit named by a damaged ledger line"] if damaged else []))
    index, = issued
    permit = records[index]
    errors = []
    if sum(isinstance(r, dict) and r.get("launch_permit_id") == permit_id for r in rows) != 1:
        errors.append("launch permit named by several runs")
    try:
        digest = permit_sha256(permit)
    except (TypeError, ValueError, RecursionError):
        # A line its canonical JSON cannot carry as UTF-8 (a lone surrogate, a non-finite number, a key that is not a
        # string, a value JSON has no form for) has no digest, so nothing it could be compared with proves the run.
        digest = None
    if digest is None:
        errors.append("launch permit not encodable")
    elif digest != row.get("launch_permit_sha256"):
        errors.append("launch permit digest mismatch")
    # The row's engine is the one family the permit line may name; a missing value never matches.
    family = (row.get("engine"),) if _name(row.get("engine")) else ()
    if not (_valid_permit(permit, family)
            and (permit["work_id"], permit["role"]) == (row.get("work_id"), row.get("role"))):
        errors.append("launch permit identity mismatch")
    if not _issued_v2(permit):
        errors.append("launch permit not issued under author-launch/v2")
    run_id = row.get("run_id")
    if not _name(run_id):
        errors.append("run id missing")
    elif permit.get("run_id") != run_id and not (_name(outer_run_id) and permit.get("run_id") == outer_run_id):
        errors.append("launch permit run mismatch")
    if damaged:
        errors.append("launch permit named by a damaged ledger line")
    later = [r for i, r in naming if i > index and _valid_void(r)]
    if any(void["work_id"] != permit["work_id"] for void in later):
        errors.append("launch permit not unique")
    if any(_releases(void, permit) for void in later):
        errors.append("launch permit voided but the run is recorded")
    if any(void["work_id"] == permit["work_id"] and not _releases(void, permit) for void in later):
        errors.append("launch permit void names another run")
    if row.get("actual_engine_families") != [permit["family"]]:
        errors.append("actual engine families differ from the launch permit")
    return ("invalid" if errors else "verified"), errors


# ---- fictitious vectors ---------------------------------------------------------------------------------------
def _compare(expect, result, out=None):
    """Names of the expected keys the outcome does not match (only names, never values)."""
    mismatches = []
    for key, value in expect.items():
        if key == "permit":
            permit = (out or {}).get("permit")
            if value is None:
                if permit is not None:
                    mismatches.append("permit")
            elif not isinstance(permit, dict) or any(permit.get(k) != v for k, v in value.items()):
                mismatches.append("permit")
        elif key not in result or result[key] != value:
            mismatches.append(key)
    return mismatches


def _default_permit_id(label):
    """The permit id of a vector or step that names none: p-LABEL while that is a usable id, as before; else (a
    sequence step's #, an id over 126 characters) p- and the SHA-256 of LABEL, usable and fixed for that label."""
    candidate = "p-" + label
    return candidate if _name(candidate) else "p-" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _void_line(shorthand, ledger):
    """The complete void a sequence step's {"void": {permit_id, work_id}} stands for: the run id of the first
    well-formed permit line (of any usable family) with that id in LEDGER, entry host and the fixed time. A run id is
    never made up: with no such line, or one naming no usable run, it is null and the void a damaged line. The step
    may state run_id, reason, entry and voided_at instead, damaged values included; any other field makes the step
    invalid."""
    if (not isinstance(shorthand, dict) or not set(VOID_SHORTHAND) <= set(shorthand)
            or set(shorthand) - set(VOID_SHORTHAND) - set(VOID_OVERRIDES)):
        raise ValueError("void step")
    permit_id = shorthand["permit_id"]
    runs = [line.get("run_id") for line in ledger if isinstance(line, dict) and _name(permit_id)
            and line.get("permit_id") == permit_id and _valid_permit(line)]
    return {"type": "void", "permit_id": permit_id, "run_id": runs[0] if runs and _name(runs[0]) else None,
            "work_id": shorthand["work_id"], "reason": "never_started", "entry": "host", "voided_at": DEFAULT_AT,
            **shorthand}


def _launch(step, snapshot, policy, label):
    stage = step.get("stage", "early")
    if stage == "permit":
        # A permit_id the step gives, valid or not, is used as given; only an absent one is defaulted.
        out = issue_permit(step["request"], snapshot, policy, step.get("permit_id", _default_permit_id(label)),
                           step.get("at", DEFAULT_AT), step.get("entry", "host"))
        return out["result"], out
    return evaluate(step["request"], snapshot, policy, stage), None


def run_document(document):
    """[(label, ok, mismatched keys)] for every vector and every sequence step of a vectors document."""
    if (not isinstance(document, dict) or document.get("format") != VECTORS_FORMAT
            or not isinstance(document.get("policy"), dict) or not isinstance(document.get("vectors"), list)
            or not isinstance(document.get("sequences"), list)):
        raise ValueError("vectors document")
    outcomes, labels = [], set()
    for vector in document["vectors"] + document["sequences"]:
        if not isinstance(vector, dict) or not _name(vector.get("id")) or vector["id"] in labels:
            raise ValueError("vector id")
        labels.add(vector["id"])
    for vector in document["vectors"]:
        policy = {**document["policy"], **vector.get("policy", {})}
        result, out = _launch(vector, vector.get("snapshot", {}), policy, vector["id"])
        mismatches = _compare(vector["expect"], result, out)
        outcomes.append((vector["id"], not mismatches, mismatches))
    for sequence in document["sequences"]:
        policy = {**document["policy"], **sequence.get("policy", {})}
        snapshot = copy.deepcopy({**SNAPSHOT_DEFAULTS, **sequence.get("snapshot", {})})
        for number, step in enumerate(sequence["steps"], 1):
            label = "%s#%d" % (sequence["id"], number)
            if "run" in step:
                snapshot["runs"].append(copy.deepcopy(step["run"]))
                continue
            if "void" in step:
                snapshot["permits"].append(_void_line(step["void"], snapshot["permits"]))
                continue
            result, out = _launch(step, snapshot, policy, label)
            if out and out["permit"]:
                snapshot["permits"].append(out["permit"])
            mismatches = _compare(step["expect"], result, out)
            outcomes.append((label, not mismatches, mismatches))
    return outcomes


def _strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def constant(value):
        raise ValueError("constant")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def main(argv):
    if len(argv) != 2:
        print("用法：python3 author_gate.py 〈向量文件.json〉", file=sys.stderr)
        return 2
    try:
        with open(argv[1], encoding="utf-8") as stream:
            outcomes = run_document(_strict_json(stream.read()))
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        print("向量文件无法读取或格式无效；内容不输出。", file=sys.stderr)
        return 2
    for label, ok, mismatches in outcomes:
        print(("通过 " if ok else "不符 ") + label + ("" if ok else "：" + "、".join(mismatches)))
    failed = sum(not ok for _, ok, _ in outcomes)
    print("共 %d 条，通过 %d 条，不符 %d 条。参考判定不是强制门禁。" % (len(outcomes), len(outcomes) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
