"""Spec & Task Steward V1 -- deterministic traceability between delegated
tasks and each repo's existing living spec (docs/SPECGUARD.md).

Admins delegate through ChatGPT or Muse and never edit specs by hand. This
module records every delegated intent at intake, matches it against active
work, compares the actual impact after completion, and proposes spec /
changelog / test / QA updates from verified evidence.

No LLM runs here and no session has to stay alive: intake runs inside the
ingress call, and a bounded reconciliation pass runs on a timer
(`SpecStewardLoop`, default every 900 s, off by default, dry_run by default).

Invariants:
- Reuse, never duplicate: the spec is the repo's existing canonical file
  named in `.projectflow/traceability.json`; module maps come from the
  ProjectFlow knowledge index; redaction from `redaction.py`; CI state from
  `ci_resolver.summarize`; the behavior-change heuristic from
  `integration_reviewer`.
- Advisory, not a gate: intake never refuses or delays a task. Duplicate /
  overlap results are returned to the caller and recorded as findings.
- Only verified facts are generated. A status is proposed only up to what
  the evidence proves (merged + CI green => implemented); verified_live and
  deployed need live evidence and are never inferred. Approved behavior is
  never changed silently: a conflict becomes an owner decision proposal.
- Nothing is assumed: a missing link is recorded as unknown, never guessed;
  tasks older than `trace_since` are counted, not judged.
- Single writer: one process (the controller) owns the steward database; a
  run lease keeps two reconciliation passes from overlapping.
- No secrets: stored request text is redacted and clipped; only a sha256
  of the full request is kept.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .integration_reviewer import MIGRATION_PATH_MARKERS, _looks_like_a_pure_test_or_doc_change
from .redaction import redact_text

_log = logging.getLogger(__name__)

#: Official name (owner-approved 2026-12-23). Earlier working names are kept as
#: aliases; IDs, tables, config key and history are unchanged by the rename.
PRODUCT_NAME = "Terminal MCP – SpecGuard V1"
ALIASES = ("Spec & Task Steward", "Living Spec & Task Traceability", "spec_steward")
POLICY_VERSION = "specguard-1.0.0"
MANIFEST_PATH = ".projectflow/traceability.json"
MANIFEST_SCHEMA = "tmcp-traceability/1"

#: Lifecycle every repo's own status words map onto (honest evidence only).
LIFECYCLE = ("requested", "approved", "in_progress", "implemented", "verified_live", "deployed")
_LIFECYCLE_RANK = {name: rank for rank, name in enumerate(LIFECYCLE)}
#: Existing REQUIREMENTS.md legend -> lifecycle. Unknown words map to None.
STATUS_WORDS = (
    ("DEPRECATED", None),
    ("DEPLOYED", "deployed"),
    ("VERIFIED_LIVE", "verified_live"),
    ("VERIFIED LOCALLY", "implemented"),
    ("VERIFIED (DISPOSABLE", "implemented"),
    ("VERIFIED", "verified_live"),
    ("IMPLEMENTED_NOT_LIVE_VERIFIED", "implemented"),
    ("IMPLEMENTED", "implemented"),
    ("IN_PROGRESS", "in_progress"),
    ("PARTIAL", "in_progress"),
    ("APPROVED", "approved"),
    ("REQUESTED", "requested"),
    ("PLANNED", "requested"),
    ("NOT ENABLED", "implemented"),
    ("TESTING", "implemented"),
    ("FIXED", "implemented"),
    ("NOT YET RUN", "requested"),
)

IMPACT_KEYS = ("module", "api", "data", "config", "ux", "dependencies", "testcases")
UNKNOWN = "unknown"

#: Finding kinds. ASK = a real gap that warrants asking Muse / an agent;
#: OWNER = needs an owner decision; the rest are informational.
#: Silent-feature-loss kinds: the affected feature's verified status is
#: withheld until the evidence proves it or the feature is explicitly retired.
REGRESSION_KINDS = frozenset({"BEHAVIOR_REMOVED", "BEHAVIOR_DISABLED", "TEST_REMOVED", "TEST_SKIPPED",
                              "TEST_WEAKENED", "MISSING_QA_EVIDENCE", "FEATURE_REMOVED_UNAPPROVED",
                              "INVENTORY_ENTRY_REMOVED", "CRITERION_UNCOVERED", "INVENTORY_ITEM_UNRESOLVED"})
ASK_KINDS = REGRESSION_KINDS | frozenset({"ORPHAN_REQUEST", "CHANGE_CLASS_MISMATCH", "INTAKE_FAILED",
                       "MISSED_SPEC_UPDATE", "SCOPE_DRIFT", "DUPLICATE_WRITER", "MISSING_FEATURE_LINK",
                       "CI_FAILED", "FALSE_DONE_RISK", "EVIDENCE_MISSING", "STATUS_AHEAD_OF_EVIDENCE",
                       "UNAPPROVED_ADDED_BEHAVIOR"})
OWNER_KINDS = frozenset({"CONFLICTING_SPEC", "RETIREMENT_REQUESTED"})
SEVERITY = {"CONFLICTING_SPEC": "high", "FALSE_DONE_RISK": "high", "DUPLICATE_WRITER": "high",
            "STATUS_AHEAD_OF_EVIDENCE": "high", "CI_FAILED": "medium", "MISSED_SPEC_UPDATE": "medium",
            "SCOPE_DRIFT": "medium", "UNAPPROVED_ADDED_BEHAVIOR": "medium", "MISSING_FEATURE_LINK": "medium", "EVIDENCE_MISSING": "medium",
            "OVERLAP": "low", "UNKNOWN_FEATURE": "low", "UNTRACED_TASK": "low",
            "IMPACT_UNDECLARED": "info", "PR_NOT_MERGED": "info", "SPEC_UNAVAILABLE": "info",
            "PROPOSED_STATUS": "info", "STALE_INTENT": "low", "UNCOVERED_FEATURES": "info",
            "BEHAVIOR_REMOVED": "high", "BEHAVIOR_DISABLED": "high", "TEST_REMOVED": "high",
            "TEST_SKIPPED": "high", "TEST_WEAKENED": "medium", "MISSING_QA_EVIDENCE": "medium",
            "FEATURE_REMOVED_UNAPPROVED": "high", "INVENTORY_ENTRY_REMOVED": "high",
            "CRITERION_UNCOVERED": "high", "INVENTORY_ITEM_UNRESOLVED": "high", "ORPHAN_REQUEST": "high", "CHANGE_CLASS_MISMATCH": "medium",
            "RETIREMENT_REQUESTED": "high", "INTAKE_FAILED": "high"}

FEATURE_ID = re.compile(r"\b([A-Z][A-Z0-9]{1,7}-F\d{3,4})\b")
_PR_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_PR_SHORT = re.compile(r"(?:\bPR\s*#|\bpull request\s*#|(?<![\w/])#)(\d{1,6})\b", re.I)
_WORD = re.compile(r"[a-z0-9][a-z0-9_.\-/]*")
_STOP = frozenset("""
a an and are as at be by for from in into is it of on or the to with this that these those
should must will would can could please make do does done fix fixes fixed add adds added
update updates updated change changes changed new task work agent claude codex muse chatgpt
va voi cho cua la cac nhung mot khi thi de duoc khong co trong tren duoi nay kia hay
lam sua them bo can phai nen viec giup hay
""".split())
MAX_PREVIEW = 240
#: On top of redaction.redact_text: owner credentials typed in plain words
#: (English + Vietnamese) never reach the steward store.
_CREDENTIAL = re.compile(
    r"(?i)\b(pass(?:word|wd|code)?|pwd|pin|otp|mã\s*pin|ma\s*pin|mật\s*khẩu|mat\s*khau|"
    r"secret|token|api[_ -]?key|cookie|session[_ -]?id)\b((?:[ \t]+[\w-]{1,12}){0,2}?[ \t]*(?:[:=]|(?:\bis\b|\blà\b|\bla\b)(?:[ \t]*[:=])?)"
    r"[ \t]*|[ \t]+)(\"(?:[^\"\\\n]|\\.)*+(?:\"|(?=\n)|$)|'(?:[^'\\\n]|\\.)*+(?:'|(?=\n)|$)|“[^”\n]*+(?:”|(?=\n)|$)|"
    r"‘[^’\n]*+(?:’|(?=\n)|$)|«[^»\n]*+(?:»|(?=\n)|$)|„[^“”\n]*+(?:[“”]|(?=\n)|$)|\d++(?:[ \t]\d++)++[^\s,;]*+(?:[,;]++[^\s,;]++)*+|[,;]*+[^\s,;]++(?:[,;]++[^\s,;]++)*+)")
#   a , or ; glued inside a value (ab;CD!23) is part of it; ", " ends it;
#   a quoted value ("alpha beta") or spaced digits (PIN: 12 34) is one value;
#   never crosses a line: the next bullet is not a value
_REDACTED_DIGIT_TAIL = re.compile(r"<REDACTED>(?:(?:[ \t]++\d++)++[^\s,;]*+(?:[,;]++[^\s,;]++)*+|(?:[,;]++[^\s,;]++)++)")
_LONG_DIGITS = re.compile(r"\b\d{9,}\b")   # phone / account / card numbers
# Possessive quantifiers (Python >= 3.11): no backtracking, linear on any input.
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}+@[\w-]++(?:\.[\w-]++)++")
# A maximal run (possessive, never fails, so finditer stays linear); glue to
# neighbouring words is handled in `_spaced_number`.
_SPACED_NUMBER = re.compile(r"(?:\+[ \t]?+)?+\(?+\d(?:\)?+[ .-]?+\(?+\d)*+")   # also (212) 555-0123
_DIGITS = re.compile(r"\d+")


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _spaced_number(m: re.Match) -> str:
    run, start, end, text = m.group(0), m.start(), m.end(), m.string
    groups = list(_DIGITS.finditer(run))
    if start > 0 and _is_word(text[start - 1]):
        groups = groups[1:]           # first group is glued to a preceding word
    if end < len(text) and _is_word(text[end]):
        groups = groups[:-1]          # last group is glued to a following word
    if not groups or sum(len(g.group()) for g in groups) < 9:
        return run
    lead = run[:groups[0].start()]
    first = 0 if lead and not lead.strip("+( \t") and not (start > 0 and _is_word(text[start - 1])) \
        else groups[0].start()
    return run[:first] + "<REDACTED_NUMBER>" + run[groups[-1].end():]


def redact_obj(value: Any) -> Any:
    """Recursive redact for JSON-shaped values stored in findings."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v) for v in value]
    return value


# JSON / quoted form: "password": "x", 'pin': 1234, token="x"
_QUOTED_CREDENTIAL = re.compile(
    r"""(?i)(["']?)(\b[\w.-]{0,64}?(?:pass(?:word|wd|code)?|pwd|pin|otp|secret|token|api[_ -]?key|apikey|"""
    r"""cookie|session[_ -]?id|authorization|credential|private[_ -]?key)[\w.-]{0,64})\1([ \t]*+[:=][ \t]*+)"""
    r"""("(?:[^"\\]|\\.)*+"|'(?:[^'\\]|\\.)*+'|[^\s,;}\]]++)""")


_KEY_CUE = re.compile(r"(?i)pass(?:word|wd|code)?|pwd|\bpin\b|_pin|pin_|otp|secret|token|api[_ -]?key|apikey|cookie|"
                      r"session[_ -]?id|authorization|credential|private[_ -]?key")
_UNQUOTED_VALUE = re.compile(r"[^\s,;{}\[\]\"'\\]++")
_JSON_LITERAL = re.compile(r"-?\d[\d.eE+-]*+|true\b|false\b|null\b")
# Escaped JSON inside a JSON string: {\"password\":\"x\"}
_ESCAPED_PAIR = re.compile(r'\\"((?:[^"\\\n]|\\[^"\n])*+)\\"[ \t]*+:[ \t]*+'
                           r'(\\"(?:[^"\\\n]|\\[^"\n])*+\\"|[^\s,;{}\[\]"\'\\]++)')


_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})|\\(.)")


def _decode_key(key: str) -> str:
    """JSON / JS escapes in a key (\\u0061 -> a): the cue check sees what a
    parser would. Linear in the key length."""
    if "\\" not in key:
        return key
    return _JSON_ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)) if (m.group(1) or m.group(2))
                            else m.group(3), key)


def _string_end(text: str, start: int, n: int) -> tuple[int, int]:
    """(index after the closing quote, -1) or (-1, index of the line end)."""
    quote, j = text[start], start + 1
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == quote:
            return j + 1, -1
        if ch == "\n":
            return -1, j
        j += 1
    return -1, n


def _redact_quoted_pairs(text: str) -> str:
    """Linear scanner for "key": value pairs (JSON and quoted forms). Every
    unescaped quote may open a key; a scan from one quote ends at the next
    same quote, so each stretch of text is read a bounded number of times.
    Legal JSON whitespace (newlines too) may surround the colon; after a
    newline only a quoted value or a JSON literal counts as the value."""
    if '"' not in text and "'" not in text:
        return text
    n, out, last, i = len(text), [], 0, 0
    dead_until = {'"': -1, "'": -1}       # no closing quote of that kind before this line end
    while i < n:
        ch = text[i]
        if ch not in "\"'" or i < dead_until[ch] or (i and text[i - 1] == "\\") or i < last:
            i += 1
            continue
        end, line_end = _string_end(text, i, n)
        if end < 0:
            dead_until[ch] = line_end
            i += 1
            continue
        k = end
        while k < n and text[k] in " \t\r\n":
            k += 1
        if k < n and text[k] in ":=" and _KEY_CUE.search(_decode_key(text[i + 1:end - 1])):
            v = k + 1
            while v < n and text[v] in " \t\r\n":
                v += 1
            crossed = "\n" in text[k + 1:v]
            stop = None
            if v < n and text[v] in "\"'":
                value_end, value_line_end = _string_end(text, v, n)
                stop = value_end if value_end >= 0 else value_line_end
            else:
                literal = (_JSON_LITERAL if crossed else _UNQUOTED_VALUE).match(text, v)
                stop = literal.end() if literal and literal.end() > v else None
            if stop is not None:
                out.append(text[last:v])
                out.append('"<REDACTED>"')
                last = i = stop
                continue
        i += 1
    out.append(text[last:])
    return "".join(out)


def _escaped_pair(m: re.Match) -> str:
    if not _KEY_CUE.search(_decode_key(m.group(1))):
        return m.group(0)
    return m.group(0)[:m.start(2) - m.start(0)] + '\\"<REDACTED>\\"'


_PEM_BEGIN = re.compile(r"-----BEGIN ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY)-----")


def _redact_pem(text: str) -> str:
    """Linear: each BEGIN looks for its END once; an unterminated key is
    redacted to the end of the text (it is still a secret)."""
    if "-----BEGIN" not in text:
        return text
    out, pos = [], 0
    while True:
        m = _PEM_BEGIN.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        end_marker = f"-----END {m.group(1)}-----"
        end = text.find(end_marker, m.end())
        out.append(text[pos:m.start()])
        if end < 0:
            out.append(f"-----BEGIN {m.group(1)}-----<REDACTED>")
            return "".join(out)
        out.append(f"-----BEGIN {m.group(1)}-----<REDACTED>{end_marker}")
        pos = end + len(end_marker)


#: Modal / obligation words: redacting them would erase the obligation.
_PROSE_AFTER_CREDENTIAL = frozenset("""
must should shall will would may might can cannot needs need never always only phải không được cần nên
""".split())


#: After "password is": a state of the credential, never its value.
_STATE_WORD = re.compile(
    r"required|needed|expired|hashed|encrypted|salted|stored|enforced|rotated|reset|changed|disabled|enabled|"
    r"locked|masked|redacted|protected|validated|verified|checked|generated|issued|revoked|compromised|leaked|"
    r"accepted|rejected|supported|allowed|forbidden|provided|configured|mandatory|optional|missing|invalid|wrong|"
    r"empty|blank|set|unset|not|never|always|still|only|now|too|sensitive|private|bắt|buộc|sai|trống")


def _credential(m: re.Match) -> str:
    """`password: x`, `pin = x`, `token is x` always redact. Without a
    separator (`password hunter2`) only a secret-looking value does -- one
    with a digit or symbol, mixed case, or 12+ letters -- so an obligation
    like "Password must expire after 30 days" stays readable."""
    separator, value = m.group(2) or " ", m.group(3)
    # Words between the noun and the separator ("password Hunter2 is ...")
    # are redacted when they look like a secret.
    parts = re.split(r"([\w-]+)", separator)
    words = [at for at, part in enumerate(parts) if at % 2 == 1]
    if words and parts[words[-1]].lower() in ("is", "là", "la"):
        words = words[:-1]                       # the separator word itself
    for at in words:
        part = parts[at]
        attached = at + 1 < len(parts) and parts[at + 1][:1] in (":", "=")   # summer=2026: one value
        if attached or not (part.isalpha() and (part.islower() or part.isupper() or part[1:].islower())):
            parts[at] = "<REDACTED>"             # password Hunter2 is ... / password Hunter2== / summer=2026
    separator = "".join(parts)
    word = separator.strip().lower().split()[-1:]
    bare = value.rstrip(".,;:")       # "Password must expire." -- the period is not the value
    state = value.rstrip(".!?:…,;")   # "A password is required!" -- only an exact state word qualifies
    if not bare or not state:
        return f"{m.group(1)}{separator}<REDACTED>"
    plain = value.isalpha() and len(value) < 16 and (value.islower() or value.isupper() or value[1:].islower())
    modal = bare.isalpha() and bare.lower() in _PROSE_AFTER_CREDENTIAL and \
        (bare.islower() or bare.isupper() or bare[1:].islower())
    if not word and (modal or plain):
        return f"{m.group(1)}{separator}{m.group(3)}"   # "Token REQUIRED for ...", "Password must ...": prose
    if word in (["is"], ["là"], ["la"]) and state.isalpha() and _STATE_WORD.fullmatch(state.lower()):
        return f"{m.group(1)}{separator}{m.group(3)}"               # "A password is required", "token is expired": a state, not a value
    return f"{m.group(1)}{separator}<REDACTED>"


_TYPO_QUOTED_CREDENTIAL = re.compile(
    r"(?i)(?<![\w-])([\"']?+)([\w-]{1,48}+(?:[ \t][\w-]{1,48}+){0,2}+)(\1)"
    r"([ \t]*+(?:[:=]|\bis\b|\blà\b)[ \t]*+)"
    r"(?:“[^”\n]*+(?:”|(?=\n)|$)|‘[^’\n]*+(?:’|(?=\n)|$)|«[^»\n]*+(?:»|(?=\n)|$)|„[^“”\n]*+(?:[“”]|(?=\n)|$))")
#   an unterminated quote is redacted to the end of its line (never rescanned: linear)
_CREDENTIAL_CUE = re.compile(r"(?i)pass(?:word|wd|code)?|pwd|\bpin\b|_pin\b|\botp\b|secret|token|api[_ -]?key|"
                             r"private[_ -]?key|cookie|session[_ -]?id|mã[ \t]+pin|mật[ \t]+khẩu")


def _typo_quoted(m: re.Match) -> str:
    if not _CREDENTIAL_CUE.search(m.group(2)):
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}<REDACTED>"


_DOUBLED_QUOTE_CREDENTIAL = re.compile(
    r"(?i)\b(pass(?:word|wd|code)?|pwd|pin|otp|mã\s*pin|ma\s*pin|mật\s*khẩu|mat\s*khau|secret|token|"
    r"api[_ -]?key|cookie|session[_ -]?id|[\w-]{0,40}?(?:secret|token|password|session[_-]?id))\b"
    r"(['\"]?+[ \t]*+(?:[:=]|\bis\b|\blà\b|\bla\b)[ \t]*+|[ \t]++)'(?:[^'\\\n]|\\.|'')*+(?:'|(?=\n)|$)")
#: A quoted value with no separator or on the next indented line (YAML
#: "password:\n  \"alpha beta\""), compound keys included (access_token).
_LOOSE_QUOTED_CREDENTIAL = re.compile(
    r"(?i)\b((?:[\w]{0,40}?[_-])?(?:pass(?:word|wd|code)?|pwd|pin|otp|secret|token|api[_ -]?key|cookie|"
    r"session[_ -]?id)|mã\s*pin|mật\s*khẩu)\b(['\"]?+(?:[ \t]*+[:=][ \t]*+\n[ \t]++|[ \t]++))"
    r"(?:\"(?:[^\"\\\n]|\\.)*+(?:\"|(?=\n)|$)|'(?:[^'\\\n]|\\.|'')*+(?:'|(?=\n)|$)|“[^”\n]*+(?:”|(?=\n)|$))")   # unterminated: to line end (linear)


def redact(text: str | None) -> str:
    text = text or ""
    if "''" in text:                              # YAML 'it''s secret567': one quoted value
        text = _DOUBLED_QUOTE_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}<REDACTED>", text)
    if any(q in text for q in "\"'“"):
        text = _LOOSE_QUOTED_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}<REDACTED>", text)
    if any(q in text for q in "“‘«„"):
        text = _TYPO_QUOTED_CREDENTIAL.sub(_typo_quoted, text)
    out = redact_text(_redact_pem(text))
    out = _redact_quoted_pairs(out)
    if '\\"' in out:
        out = _ESCAPED_PAIR.sub(_escaped_pair, out)
    out = _QUOTED_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(1)}{m.group(3)}\"<REDACTED>\"", out)
    out = _CREDENTIAL.sub(_credential, out)
    out = _REDACTED_DIGIT_TAIL.sub("<REDACTED>", out)   # "PIN: 12 34": the shared pass took only "12"
    out = _EMAIL.sub("<REDACTED_EMAIL>", out)
    out = _SPACED_NUMBER.sub(_spaced_number, out)
    return _LONG_DIGITS.sub("<REDACTED_NUMBER>", out)
MAX_BEHAVIOR = 600
MAX_SKIP_CASES = 2000      # skipped parametrize cases listed per test (beyond: compared by digest)
MAX_PR_REFS = 5


# ---------------------------------------------------------------------------
# Manifest + spec parsing (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Feature:
    feature_id: str
    title: str
    status_text: str
    lifecycle: str | None


@dataclass(frozen=True)
class RepoSpec:
    repo: str
    prefix: str
    spec_path: str
    features: dict[str, Feature]
    manifest: dict[str, Any]
    module_paths: dict[str, tuple[str, ...]]


def lifecycle_of(status_text: str) -> str | None:
    upper = status_text.upper()
    for word, mapped in STATUS_WORDS:
        if upper.lstrip("*_ ").startswith(word):
            return mapped
    return None


def parse_feature_matrix(text: str, prefix: str) -> dict[str, Feature]:
    """Feature rows of a markdown table whose first cell starts with an ID
    `<prefix>NNN`. The row's last cell is its status, as written."""
    features: dict[str, Feature] = {}
    # Outer pipes are optional in markdown tables; an inner pipe is required.
    # Parsed by splitting (linear), never by a backtracking whole-line regex.
    head = re.compile(re.escape(prefix) + r"(\d{3,4})(?![\w])")
    for line in text.splitlines():
        cells = line.strip()
        if "|" not in cells:
            continue
        if cells.startswith("|"):
            cells = cells[1:]
        if cells.endswith("|"):
            cells = cells[:-1]
        parts = cells.split("|")
        if len(parts) < 2:
            continue
        first = parts[0].strip()
        match = head.match(first)
        if not match:
            continue
        feature_id = prefix + match.group(1)
        title = first[match.end():].strip(" —-:")
        status = parts[-1].strip()
        if feature_id in features:
            raise ValueError(f"duplicate feature id {feature_id}")
        features[feature_id] = Feature(feature_id, title, status, lifecycle_of(status))
    return features


def load_manifest(repo_root: Path) -> dict[str, Any]:
    path = Path(repo_root) / MANIFEST_PATH
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ValueError(f"{path}: schema must be {MANIFEST_SCHEMA}")
    for key in ("repo", "feature_prefix", "spec"):
        if not isinstance(manifest.get(key), str) or not manifest[key]:
            raise ValueError(f"{path}: {key} is required")
    return manifest


def load_repo_spec(repo_root: Path) -> RepoSpec:
    root = Path(repo_root)
    manifest = load_manifest(root)
    spec_text = (root / manifest["spec"]).read_text(encoding="utf-8")
    module_paths: dict[str, tuple[str, ...]] = {}
    knowledge = manifest.get("knowledge")
    if knowledge and (root / knowledge).is_file():
        try:
            modules = json.loads((root / knowledge).read_text(encoding="utf-8")).get("modules") or {}
            module_paths = {name: tuple(entry.get("paths") or ()) for name, entry in modules.items()
                            if isinstance(entry, dict)}
        except (ValueError, AttributeError):
            module_paths = {}
    return RepoSpec(manifest["repo"], manifest["feature_prefix"], manifest["spec"],
                    parse_feature_matrix(spec_text, manifest["feature_prefix"]), manifest, module_paths)


# ---------------------------------------------------------------------------
# Intent normalisation + matching (pure)
# ---------------------------------------------------------------------------

def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def intent_tokens(text: str) -> frozenset[str]:
    words = (_stem(w.strip("._-/")) for w in _WORD.findall(_fold(text or "")))
    return frozenset(w for w in words if w and w not in _STOP and (len(w) >= 3 or w.isdigit()))


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a and b else 0.0


def normalize_impact(raw: Any) -> dict[str, list[str] | str]:
    """Every impact category present; missing or empty => 'unknown'."""
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, list[str] | str] = {}
    for key in IMPACT_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip() and value.strip().lower() != UNKNOWN:
            value = [value]
        if isinstance(value, (list, tuple)) and value:
            items = sorted({str(v).strip() for v in value if str(v).strip()})[:50]
            out[key] = [redact(v)[:120] for v in items] or UNKNOWN
        else:
            out[key] = UNKNOWN
    return out


def _impact_set(impact: dict[str, Any], keys: Iterable[str] = ("module", "api", "data", "config")) -> set[str]:
    return {f"{k}:{v.lower()}" for k in keys for v in (impact.get(k) if isinstance(impact.get(k), list) else ())}


def classify_pair(new: dict[str, Any], old: dict[str, Any]) -> str | None:
    """DUPLICATE (same intent, any wording), OVERLAP (same scope, different
    intent) or None. Deterministic; never semantic guessing beyond tokens."""
    if new["repo"] != old["repo"] or new["repo"] == UNKNOWN:
        return None
    features_new, features_old = set(new["feature_ids"]), set(old["feature_ids"])
    tokens_sim = jaccard(new["tokens"], old["tokens"])
    impact_new, impact_old = _impact_set(new["impact"]), _impact_set(old["impact"])
    impact_shared = bool(impact_new & impact_old)
    same_impact = bool(impact_new) and impact_new == impact_old
    if features_new and features_new == features_old and (tokens_sim >= 0.25 or same_impact):
        return "DUPLICATE"
    if tokens_sim >= 0.6 and (impact_shared or (not impact_new and not impact_old)) \
            and not (features_new and features_old and not features_new & features_old):
        return "DUPLICATE"
    if (features_new & features_old) or impact_shared:
        return "OVERLAP"
    return None


def extract_feature_ids(*texts: str | None) -> list[str]:
    found: dict[str, None] = {}          # ordered set: linear
    for text in texts:
        for fid in FEATURE_ID.findall(text or ""):
            found.setdefault(fid, None)
    return list(found)


_CRIT_BULLET = re.compile(r"^\s*+(?:[-*+•]|\d{1,4}[.)]|AC\d*[:.)-])\s++(\S.*)$")
#: Labels that start a section of a different kind: they close an open
#: acceptance section (any other prose keeps it open -- over-inclusion of a
#: note is safer than losing a criterion).
_CLOSING_LABEL = re.compile(
    r"(?i)[ \t]*+(?:\*\*|__)?+(?:context|background|notes?|references?|links?|out[ \t]+of[ \t]+scope|"
    r"non[- ]goals?|open[ \t]+questions?|risks?|history|related|see[ \t]+also|ghi[ \t]+ch[úu]|"
    r"b[ốo]i[ \t]+c[ảa]nh|tham[ \t]+kh[ảa]o|ngo[àa]i[ \t]+ph[ạa]m[ \t]+vi)(?:\*\*|__)?+[ \t]*+[:：]")
_CLOSING_WORDS = (r"context|background|notes?|references?|links?|out[ \t]+of[ \t]+scope|"
                  r"non[- ]goals?|open[ \t]+questions?|risks?|history|related|see[ \t]+also|ghi[ \t]+ch[úu]|"
                  r"b[ốo]i[ \t]+c[ảa]nh|tham[ \t]+kh[ảa]o|ngo[àa]i[ \t]+ph[ạa]m[ \t]+vi")
_CLOSING_TITLE = re.compile(rf"(?i)(?:\*\*|__)?+(?:{_CLOSING_WORDS})(?:\*\*|__)?+[ \t]*+[:：]?[ \t#]*")
_MD_HEADING = re.compile(r"^[ \t]*+(#{1,6})[ \t]")
_RULE_LINE = re.compile(r"^[ \t]*+(?:=++|-{3,}+|\*{3,}+|_{3,}+)[ \t]*+$")
_EMPTY_BULLET = re.compile(r"^\s*+(?:[-*+•]|\d{1,4}[.)]|AC\d*[:.)-])\s*+$")
_CRIT_WORDS = re.compile(r"(?i)\b(must|must not|never|always|shall|should not|required?|ensure|preserve|keep|"
                         r"retain|do not|don't|support|"
                         r"phải|không được|khong duoc|bắt buộc|bat buoc|luôn|luon|cấm|cam|giữ|giu|đảm bảo|dam bao)\b")
#: A heading that opens an acceptance list: every bullet under it is a criterion.
_CRIT_SECTION = re.compile(r"(?i)^\s*+(?:#++\s*+)?(?:\*\*|__|\*|_)?(?:acceptance(?:\s+criteria)?|AC|done when|definition of done|"
                           r"tiêu chí(?:\s+nghiệm thu)?|tieu chi|nghiệm thu|nghiem thu)(?![^\W_])(?:[ \t]*+[(\[][^)\]\n]{0,60}+[)\]])?+"
                           r"\s*+(?:\*\*|__|\*|_)?+(?:[ \t]*+[(\[][^)\]\n]{0,60}+[)\]])?+\s*+(?:#++\s*+)?"
                           r"(?:[:：]\s*+(?:\*\*|__|\*|_)?+\s*+(.*))?$")


_WORD = re.compile(r"[\w]+", re.UNICODE)


def criterion_sha(text: str) -> str:
    """Order-preserving: 'copy A to B' and 'copy B to A' stay distinct; only
    case, accents, punctuation and spacing are normalised."""
    norm = re.sub(r"\s+", " ", _fold(text or "").lower()).strip(" .;,!?")
    norm = re.sub(r"\s*([^\w\s])\s*", r"\1", norm)        # "a , b" == "a, b"; "< 100" != "> 100"
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


MAX_CRITERIA = 5000
MAX_CRITERION_CHARS = 1000


_SALT = uuid.uuid4().bytes


def _salted(text: str) -> str:
    return hashlib.sha256(_SALT + text.encode()).hexdigest()[:10]


def extract_criteria(text: str | None, declared: Any = None, limit: int = MAX_CRITERIA) -> list[str]:
    """Acceptance criteria, deterministic: the declared list wins; else
    bullet lines and sentences that state an obligation. Redacted, clipped,
    distinct by normalised wording (reworded duplicates collapse)."""
    # Redact the WHOLE text first: a secret never gets separated from the
    # key that marks it by line or sentence splitting (multi-line JSON too).
    raw_text = text or ""
    redacted_text = redact(raw_text)
    doc = hashlib.sha256(raw_text.encode()).hexdigest()[:16]
    # (text, position key): a criterion that redaction changed gets a salted
    # digest of its position in its request, so obligations that redaction
    # would make identical ("token refresh" / "token revocation") stay apart.
    items: list[tuple[str, str]] = []
    if isinstance(declared, str):
        declared = [declared]
    if isinstance(declared, (list, tuple)):
        items = [(str(x), "d:" + str(x)) for x in declared if isinstance(x, (str, int, float)) and str(x).strip()]
    # Obligations in the text are kept too (declared + acceptance sections +
    # bullets + prose): a request mixing formats never loses a part.
    in_section = False
    pending: list[Any] | None = None     # [parts, in_section]: a bullet and its wrapped lines

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            bullet_text = " ".join(part for part in pending[0] if part)
            if bullet_text and (pending[1] or _CRIT_WORDS.search(bullet_text)):
                items.append((bullet_text, f"t:{doc}#{len(items)}"))
            pending = None

    lazy = False                               # the line above belongs to the pending bullet
    section_items = False                      # the open section already has a bullet
    section_level = 0                          # '#' depth of the open section's heading (0: a label)
    section_line = False                       # the previous line opened the section (setext title?)
    for line in redacted_text.splitlines():
        if _RULE_LINE.match(line):
            if section_line and in_section and not section_level and line.strip()[:1] in "=-":
                section_level = 1 if line.strip()[0] == "=" else 2   # "Acceptance criteria" + "===" is an h1
            section_line = False
            continue                              # setext underline / rule: never closes a section
        section_line = False
        if pending is not None and not line.strip():
            lazy = False
            continue                              # a blank line inside a bullet keeps it open
        if pending is not None and (line[:1] in (" ", "\t") or lazy) and not _CRIT_BULLET.match(line) \
                and not _EMPTY_BULLET.match(line) and not _CRIT_SECTION.match(line) \
                and not _MD_HEADING.match(line):
            pending[0].append(line.strip())       # wrapped / lazy / next-paragraph continuation
            lazy = True
            continue
        flush()
        lazy = False
        heading = _MD_HEADING.match(line)
        if in_section and heading and _CLOSING_TITLE.fullmatch(line.lstrip().lstrip("#").strip()):
            in_section = False                     # "## Notes" / "### Out of scope": not criteria
            section_level = 0
        elif in_section and heading and not section_level and not _CRIT_SECTION.match(line):
            section_level = len(heading.group(1)) - 1   # "Acceptance criteria:" then "### Export": a sub-heading
        if in_section and heading and section_level and len(heading.group(1)) > section_level:
            section_items = False        # a sub-heading (### Export): its intro prose is allowed again
            title = line.lstrip().lstrip("#").strip()
            inline = _CRIT_SECTION.match(line)
            if inline and (inline.group(1) or "").strip():
                items.append((inline.group(1), f"t:{doc}#{len(items)}"))   # "### Acceptance criteria: CSV available"
            elif _CRIT_WORDS.search(title) and len(title) >= 6:
                items.append((title, f"t:{doc}#{len(items)}"))   # "### Must preserve CSV headers"
            continue
        section = _CRIT_SECTION.match(line)
        if section:
            in_section, section_items = True, False
            section_level = len(heading.group(1)) if heading else 0
            section_line = not heading
            if (section.group(1) or "").strip():
                items.append((section.group(1), f"t:{doc}#{len(items)}"))   # "Acceptance criteria: Must log."
            continue
        bullet = _CRIT_BULLET.match(line)
        if bullet:
            pending = [[bullet.group(1)], in_section]
            section_items = section_items or in_section
            lazy = True
            continue
        if _EMPTY_BULLET.match(line):
            pending = [[""], in_section]  # "-" with its text on the next, indented line
            section_items = section_items or in_section
            lazy = True
            continue
        if not line.strip():
            continue                     # never closes an acceptance section
        if heading or (section_items and _CLOSING_LABEL.match(line)):
            in_section = False           # another heading, or a non-criteria label ("Context:") after the list
        # Prose inside the section ("All of the following apply.", "For
        # import:") keeps it open; its sentences are still read below.
        for sentence in re.split(r"(?<=[.!?;])\s++", line):
            if _CRIT_WORDS.search(sentence) and len(sentence.strip()) >= 6:
                items.append((sentence, f"t:{doc}#{len(items)}"))
    flush()
    out, seen = [], set()
    for item, position in items:
        raw = item.strip()
        clean = redact(raw)
        if clean != raw or "<REDACTED" in clean:      # redaction touched it
            clean += f" [ac:{_salted(position if position.startswith('t:') else raw)}]"
        sha = criterion_sha(clean)
        if len(clean) > MAX_CRITERION_CHARS:      # clipped text carries the full text's hash: stays distinct
            clean = clean[:MAX_CRITERION_CHARS - 20] + f" …[ac:{sha[:12]}]"
        if clean and sha not in seen:
            seen.add(sha)
            out.append(clean)
    if len(out) > limit:
        raise ValueError(f"TOO_MANY_CRITERIA: {len(out)} > {limit}")   # loud, never a silent cut
    return out


#: An approval is a reference to an EXISTING approval/scope/delegation
#: record ("dlg_…", "delegation:…", "scope:…", "approval:…", "owner:…"), never
#: a boolean, a bare word or a character of a string.
_APPROVAL_REF = re.compile(r"^(?:dlg_[A-Za-z0-9_]{4,64}|(?:delegation|scope|approval|owner|grant)[:_][\w.:/-]{3,80})$")


_LABEL = re.compile(r"[A-Za-z0-9_.:>#/-]{1,60}")
CHANGE_KINDS = ("behavior", "behavior_change_of_approved", "refactor", "chore", "read_only", "retire", "unknown")


def _safe_label(value: Any, default: str = UNKNOWN) -> str:
    """Provenance labels (source, change kind) come from callers: keep a
    plain label, otherwise only a hash (never a credential verbatim)."""
    text = str(value or default)
    if _LABEL.fullmatch(text) and redact(text) == text:
        return text
    return "h:" + hashlib.sha256(text.encode()).hexdigest()[:16]


def _safe_key(key: str) -> str:
    """Idempotency keys are stored as given unless redaction would change
    them; then only a stable hash is kept (distinct secrets stay distinct)."""
    key = str(key)
    return key[:200] if redact(key) == key and len(key) <= 200 else "k:" + hashlib.sha256(key.encode()).hexdigest()[:40]


def approval_refs(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        value = [value] if isinstance(value, str) else []
    # A reference that redaction would change carries a secret: never stored
    # (and never counted as an approval).
    return [v for v in value if isinstance(v, str) and _APPROVAL_REF.fullmatch(v.strip())
            and redact(v) == v and not _KEY_CUE.search(v)][:10]


def _merge_acceptance(*values: Any, _depth: int = 0) -> list[str] | None:
    out: list[str] = []
    for value in values:
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                parsed = json.loads(value)
            except Exception:  # noqa: BLE001 -- not JSON: "[UI] keep albums" is a plain criterion
                parsed = None
            if isinstance(parsed, list):
                value = parsed
        if isinstance(value, str):
            if value.strip():
                out.append(value)
        elif isinstance(value, (list, tuple)) and _depth < 4:
            for item in value:
                if isinstance(item, str):
                    if item.strip():
                        out.append(item)
                elif isinstance(item, (list, tuple)):
                    out += _merge_acceptance(item, _depth=_depth + 1) or []
                elif isinstance(item, (int, float)) and not isinstance(item, bool):
                    out.append(str(item))
    return out or None


# Owner Requirement First: an executor names user-visible behavior it added
# beyond the request on an "Added behavior:" line (same line, or a list right
# below). Line-anchored so a sentence that merely mentions the label is not a
# report. Best effort: unlabelled prose is not read.
_ADDED_BEHAVIOR = re.compile(
    r"^[ \t>]*(?:[-*+•][ \t]+)?(?:\*\*|__)?(?:added(?:[ \t]+user-visible)?[ \t]+behaviou?rs?"
    r"|hành[ \t]+vi[ \t]+(?:được[ \t]+)?thêm)(?:\*\*|__)?[ \t]*:(?:\*\*|__)?[ \t]*(.*)$", re.IGNORECASE)
_ADDED_NONE = re.compile(r"^(?:none|n/?a|nothing|no|không(?:[ \t]+có)?|-|—)[ \t.]*$", re.IGNORECASE)
_LIST_ITEM = re.compile(r"^[ \t>]*(?:[-*+•]|\d{1,3}[.)])[ \t]+(.+)$")
# A citation inside a negation ("not approved by owner:x") is never coverage.
_NEGATED = re.compile(r"(?i)\b(?:not|never|without|no|unapproved|unauthori[sz]ed|denied|rejected|"
                      r"chưa|không)\b")
MAX_ADDED_ITEMS = 20
MAX_ADDED_ITEM_CHARS = 500   # per item: bounds matching and keys
MAX_PR_BODY = 20000          # a body at this length was clipped by the resolver
MAX_SETTLEMENT_REASON = 2000  # likewise for a stored completion reason


def added_behavior_items(text: str | None) -> tuple[list[str], bool]:
    """(items, truncated): items an executor reported as added beyond the
    request ("none" is none); truncated when more than MAX_ADDED_ITEMS or
    when an item was clipped (a clipped citation must never count)."""
    items: list[str] = []
    clipped = False
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        match = _ADDED_BEHAVIOR.match(line)
        if not match:
            continue
        found = [match.group(1).strip()] if match.group(1).strip() else []
        if not found:
            for nxt in lines[i + 1:]:
                bullet = _LIST_ITEM.match(nxt)
                if bullet:
                    found.append(bullet.group(1).strip())
                elif found and nxt[:1] in (" ", "\t") and nxt.strip():
                    found[-1] += " " + nxt.strip()     # a wrapped item continues, indented
                elif nxt.strip():
                    break                  # blank lines may separate items (a loose list)
        kept = [x for x in found if not _ADDED_NONE.match(x)]
        clipped |= any(len(x) > MAX_ADDED_ITEM_CHARS for x in kept)
        items += [x[:MAX_ADDED_ITEM_CHARS] for x in kept]
    items = list(dict.fromkeys(items))
    return items[:MAX_ADDED_ITEMS], clipped or len(items) > MAX_ADDED_ITEMS


def extract_added_behavior(text: str | None) -> list[str]:
    return added_behavior_items(text)[0]


def _added_key(item: str, citation: re.Pattern[str] | None = None) -> str:
    """The behavior itself, so a later report that only adds a citation is
    the same finding. Only this intent's own citations (``citation``: its
    criterion IDs, ac-hashes and recorded approval refs) are dropped, with a
    bracketed remark holding one; other text, identifiers and remarks stay,
    then spacing and final punctuation are normalized (case is kept)."""
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFC", item[:MAX_ADDED_ITEM_CHARS]))
    if citation is not None:
        text = re.sub(r"\([^()]*\)|\[[^\[\]]*\]", lambda m: " " if citation.search(m.group(0)) else m.group(0),
                      text)
        # A connective counts only as a whole word after a space ("/users/by"
        # keeps its path); single spaces only, so no overlapping quantifiers.
        text = re.sub(r"(?:[,;]? (?:(?:approved by|per|see|via|by) )?|^)(?:" + citation.pattern + ")", " ", text)
    # Case is kept: /Admin and /admin may be different behaviors.
    norm = re.sub(r"\s+", " ", text).strip().rstrip(".;,!:-— ")
    return hashlib.sha256((norm or item).encode()).hexdigest()[:12]


def extract_pr_refs(text: str | None, default_repo: str | None) -> list[tuple[str, int]]:
    refs: list[tuple[str, int]] = []
    for repo, number in _PR_URL.findall(text or ""):
        refs.append((repo, int(number)))
    if default_repo and default_repo != UNKNOWN:
        stripped = _PR_URL.sub(" ", text or "")
        for number in _PR_SHORT.findall(stripped):
            refs.append((default_repo, int(number)))
    return list(dict.fromkeys(refs))[:10]      # ordered dedupe, linear


def actual_impact(changed_paths: list[str], module_paths: dict[str, tuple[str, ...]],
                  manifest: dict[str, Any]) -> dict[str, list[str]]:
    """Map a diff onto the same impact categories, from the repo's own maps."""
    modules: set[str] = set()
    for path in changed_paths:
        for name, prefixes in module_paths.items():
            if any(path == p or path.startswith(p.rstrip("/") + "/") for p in prefixes):
                modules.add(name)
    markers = manifest.get("impact_markers") or {}
    def hit(key: str, default: tuple[str, ...]) -> list[str]:
        needles = tuple(markers.get(key) or default)
        return sorted(p for p in changed_paths if any(n in p for n in needles))
    return {
        "module": sorted(modules),
        "api": hit("api", ()),
        "data": hit("data", MIGRATION_PATH_MARKERS),
        "config": hit("config", ("config", ".yaml", ".toml", ".env")),
        "ux": hit("ux", ("dashboard", "static/", ".html", ".css")),
        "testcases": sorted(p for p in changed_paths if "test" in p.lower()),
    }


# -- change classification (multi-label) ---------------------------------------
CHANGE_LABELS = ("bug", "feature", "upgrade", "refactor", "security", "data", "release", "chore", "docs",
                 "read_only")
_LABEL_WORDS = {
    "bug": r"fix|bug|regression|broken|crash|hotfix|lỗi|loi|sửa|sua|hỏng|hong",
    "feature": r"new feature|\bfeature\b|support for|add(?:s|ed)? (?:an? )?(?:new )?(?:screen|button|option|"
               r"endpoint|tool|page|setting|mode|command|report)|thêm (?:tính năng|chức năng|nút|màn)|tính năng|"
               r"tinh nang|chức năng mới",
    "upgrade": r"upgrade|bump|update (?:to|the) |nâng cấp|nang cap|dependency",
    "refactor": r"refactor|clean ?up|rename|restructure|tách|tach",
    "security": r"security|vulnerab|cve|auth\w*|permission|secret|token|credential|redact|bảo mật|bao mat",
    "data": r"migration|schema|database|backfill|data loss|dữ liệu|du lieu|sqlite",
    "release": r"release|deploy|rollout|roll out|apk|publish|phát hành|phat hanh|\bvc\d{3}\b",
    "chore": r"\bchore\b|housekeeping|ci config",
    "docs": r"\bdocs?\b|documentation|tài liệu|tai lieu|readme",
}
_LABEL_RX = {k: re.compile(rf"(?i)(?:{v})") for k, v in _LABEL_WORDS.items()}
_SECURITY_PATHS = ("auth", "secret", "redact", "permission", "security", "crypt", "token", "credential")
_RELEASE_FILE = re.compile(r"(?i)^(changelog(\.md)?|version(\.txt|\.py)?|build\.gradle(\.kts)?|"
                           r"pyproject\.toml|package\.json|setup\.py)$")
_RELEASE_DIR = ("/release", "release/", ".github/workflows/", "deploy/", "systemd/")
_UPGRADE_FILE = re.compile(r"(?i)^(requirements[\w.-]*\.txt|package-lock\.json|poetry\.lock|uv\.lock|"
                           r"libs\.versions\.toml|go\.sum|cargo\.lock|yarn\.lock|pnpm-lock\.yaml)$")


def classify_intake(text: str | None, trace: dict[str, Any] | None = None) -> list[str]:
    """Labels at delegation: the declared `change_class` (str or list) plus
    deterministic keyword cues (EN + VI); `unknown` when nothing applies."""
    trace = trace or {}
    declared = trace.get("change_class") or trace.get("change_classes") or []
    declared = [declared] if isinstance(declared, str) else list(declared)
    labels = {str(x).lower() for x in declared if str(x).lower() in CHANGE_LABELS}
    exempt = str(trace.get("docs_exempt") or "").lower()
    if exempt in {"refactor", "chore", "read_only"}:
        labels.add(exempt)
    if not declared:
        folded = text or ""
        labels |= {k for k, rx in _LABEL_RX.items() if rx.search(folded)}
    return sorted(labels) or [UNKNOWN]


def classify_diff(changed_paths: list[str], impact: dict[str, Any] | None = None) -> list[str]:
    """Labels the actual diff proves (path-level; never `bug` vs `feature`,
    which a path list cannot tell apart)."""
    labels: set[str] = set()
    low = [p.lower() for p in changed_paths]
    if impact and impact.get("data"):
        labels.add("data")
    if any(any(m in p for m in _SECURITY_PATHS) for p in low):
        labels.add("security")
    base = [p.rsplit("/", 1)[-1] for p in low]
    if any(_RELEASE_FILE.match(b) for b in base) or any(any(d in p for d in _RELEASE_DIR) for p in low):
        labels.add("release")
    if any(_UPGRADE_FILE.match(b) for b in base):
        labels.add("upgrade")
    if changed_paths and behavior_changing(changed_paths):
        labels.add("behavior")
    elif changed_paths:
        labels.add("docs_or_tests")
    return sorted(labels)


def behavior_changing(changed_paths: list[str]) -> bool:
    return bool(changed_paths) and not _looks_like_a_pure_test_or_doc_change(changed_paths)


# ---------------------------------------------------------------------------
# Release feature inventory: candidate vs last accepted release (pure-ish)
# ---------------------------------------------------------------------------

INVENTORY_SCHEMA = "tmcp-feature-inventory/1"
_SKIP = re.compile(r"(\bpytest\.mark\.(skip|xfail)|pytest\.skip\(|\b(?:it|test|describe)\.(?:skip|todo)\(|"
                   r"\bx(?:it|test|describe)\(|@Disabled\b|@Ignore\b|\bt\.skip\(|\{\s*+skip\s*+:\s*+true|"
                   r"@unittest\.(?:skip|expectedFailure)|\bskipTest\(|@(?:skip|skipIf|skipUnless)\b)")
#: Skips that disable every test of a file (enclosing classes / describes
#: are checked separately, per test).
_FILE_SKIP = re.compile(r"^(?:pytestmark[ \t]*+=.*\b(?:skip|xfail)|__test__[ \t]*+=[ \t]*+False|"
                        r"[ \t]*+pytest\.skip\(.*allow_module_level)", re.M)
_COMMENT_PREFIXES = ("#", "//", "/*", "*", "<!--", "--")
_ASSERT = re.compile(r"\b(assert\w*|expect\s*\(|should\.|check\w*\(|verify\w*\()")
_TEST_START = re.compile(r"^[ \t]*+(?:async[ \t]++)?(?:def[ \t]++test_|x?(?:it|test|describe)(?:\.\w++)*+[ \t]*+\(|@Test\b|"
                         r"(?:public[ \t]++)?void[ \t]++test)", re.M)


class GitReadError(RuntimeError):
    """A read failed for a reason other than 'this path is not in that commit'."""


MAX_GIT_BYTES = 4 * 1024 * 1024


def git_show(repo_root: str | Path, ref: str, path: str, *, runner: Callable[..., Any] | None = None) -> str | None:
    """File content at a commit SHA without touching the working tree.
    None only when the path is absent from that commit; any other failure
    (timeout, bad object, oversize) raises GitReadError -- never 'removed'."""
    import subprocess
    run = runner or subprocess.run
    if not re.fullmatch(r"[0-9a-f]{40}", ref or ""):
        raise GitReadError(f"git_show needs a resolved commit sha, got {ref!r}")
    if not path or ".." in path.split("/") or path.startswith(("/", "-")) or "\x00" in path:
        raise GitReadError(f"unsafe path {path!r}")
    try:
        # `ls-tree` must read every tree on the path: it fails on a missing or
        # corrupt tree object, and prints nothing only when the path is
        # genuinely absent from a readable tree.
        listing = run(["git", "-C", str(repo_root), "ls-tree", "-z", ref, "--", path], capture_output=True,
                      text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
        if listing.returncode != 0:
            raise GitReadError(f"tree of {ref[:12]} unreadable for {path}")
        if not listing.stdout.strip("\x00").strip():
            return None
        size = run(["git", "-C", str(repo_root), "cat-file", "-s", f"{ref}:{path}"], capture_output=True,
                   text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
        if size.returncode != 0 or int(size.stdout.strip() or 0) > MAX_GIT_BYTES:
            raise GitReadError(f"{path} unreadable or larger than {MAX_GIT_BYTES} bytes")
        done = run(["git", "-C", str(repo_root), "show", f"{ref}:{path}"], capture_output=True, text=True,
                   timeout=30, check=False, stdin=subprocess.DEVNULL)
    except GitReadError:
        raise
    except Exception as exc:  # noqa: BLE001 -- timeout, OSError: unknown, never "absent"
        raise GitReadError(f"git read failed: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise GitReadError(f"git show failed for {path}")
    return done.stdout


def git_rev(repo_root: str | Path, ref: str) -> str | None:
    import subprocess
    if not ref or ref.startswith("-") or len(ref) > 200 or any(ch in ref for ch in "\x00\n\r "):
        return None
    try:
        done = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                              capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _line_at(text: str, start: int) -> tuple[str, int]:
    """(line text without newline, index of the next line start)."""
    end = text.find("\n", start)
    end = len(text) if end < 0 else end
    return text[start:end], end + 1


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _is_comment(stripped: str) -> bool:
    return stripped.startswith(_COMMENT_PREFIXES)


def _balance(line: str) -> int:
    return sum(line.count(c) for c in ")]}") - sum(line.count(c) for c in "([{")


def _decorator_start(text: str, line_start: int, limit: int = 200) -> int:
    """Start of the decorator / annotation group directly above a line,
    multi-line decorators included (`@pytest.mark.skipif(\n  ...,\n)`)."""
    committed, pos, pending, steps = line_start, line_start, 0, 0
    while pos > 0 and steps < limit:
        steps += 1
        prev_start = text.rfind("\n", 0, pos - 1) + 1
        line = text[prev_start:pos - 1]
        stripped = line.strip()
        if stripped.startswith("@"):
            pending += _balance(line)
            if pending <= 0:
                pending, committed = 0, prev_start
            pos = prev_start
            continue
        if pending > 0 or (stripped and _balance(line) > 0):
            pending += _balance(line)          # perhaps inside a multi-line decorator
            pos = prev_start
            continue
        if stripped and _is_comment(stripped):
            pos = prev_start                   # a comment between decorators and the test
            continue
        break
    return committed


def _block_end(text: str, decl_start: int) -> int:
    """End of the test that starts at `decl_start`: the first later line,
    not blank or a comment, indented no deeper than the declaration (a
    closing-bracket line such as `});` still belongs to it). No length cap."""
    decl, pos = _line_at(text, decl_start)
    base = _indent(decl)
    while pos < len(text):
        line, nxt = _line_at(text, pos)
        stripped = line.strip()
        if stripped and not _is_comment(stripped) and _indent(line) <= base:
            if stripped[0] in ")]}":
                if not stripped.endswith(":"):
                    return nxt                  # JS/Java closer: part of the test
            else:
                return pos
        pos = nxt
    return len(text)


def _enclosing_headers(text: str, decl_start: int) -> list[str]:
    """Enclosing class / describe header lines with their decorators."""
    decl, _ = _line_at(text, decl_start)
    level, pos, out = _indent(decl), decl_start, []
    while level > 0 and pos > 0:
        prev_start = text.rfind("\n", 0, pos - 1) + 1
        line = text[prev_start:pos - 1]
        stripped = line.strip()
        pos = prev_start
        if stripped.startswith("pytestmark") and _indent(line) <= _indent(decl):
            out.append(_statement(text, prev_start))         # class-level pytestmark
        if stripped and not _is_comment(stripped) and _indent(line) < level:
            level = _indent(line)
            out.append(text[_decorator_start(text, prev_start):pos + len(line)])
    return out


_PY_SKIP_NAME = re.compile(r"skip\w*|xfail|expectedFailure|SkipTest|importorskip")
_PY_ASSERT_CALL = re.compile(r"^(?:assert\w*|fail\w*|expect\w*|raises|warns|deprecated_call|approx)$", re.I)


def _py_test_info(text: str, name: str) -> dict[str, Any] | None:
    """Exact answer for a Python test file (None when it does not parse):
    the function (top level or in classes), skipped by any decorator,
    enclosing class decorator or `pytestmark`, module `pytestmark` /
    `__test__ = False` / `pytest.skip(..., allow_module_level=True)`, or a
    skip call in its body; assertions counted on the syntax tree (comments
    never count)."""
    import ast
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None

    def dotted_last(node: Any) -> str:
        """Last component of what a decorator / mark / call names:
        pytest.mark.skipif(...) -> 'skipif'. Arguments never count."""
        if isinstance(node, ast.Call):
            node = node.func
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Name):
            return node.id
        return ""

    def dotted_full(node: Any) -> str:
        if isinstance(node, ast.Call):
            node = node.func
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return ".".join(reversed(parts))

    imported_skips = {alias.asname or alias.name for stmt in ast.walk(tree) if isinstance(stmt, ast.ImportFrom)
                      and (stmt.module or "").split(".")[0] in ("pytest", "unittest", "_pytest")
                      for alias in stmt.names if _PY_SKIP_NAME.fullmatch(alias.name)}

    def runner_skip_call(node: Any) -> bool:
        """pytest.skip(...), pytest.xfail(...), self.skipTest(...), or a skip
        imported from pytest/unittest -- never an app method like cursor.skip(2)."""
        full = dotted_full(node)
        return full in ("pytest.skip", "pytest.xfail", "pytest.importorskip") or full.endswith(".skipTest") \
            or full in imported_skips

    skip_named_cache: dict[int, bool] = {}

    def skip_named(node: Any) -> bool:
        """A skip mark / decorator / call by its NAME (pytest.mark.skip,
        unittest.skipIf, pytest.skip, a list of marks): parameter values
        such as parametrize("a", [Action.skip]) never count. Cached per node
        (a chained assignment shares its value)."""
        if node is None:
            return False
        if id(node) not in skip_named_cache:
            skip_named_cache[id(node)] = skip_named_uncached(node)
        return skip_named_cache[id(node)]

    def skip_named_uncached(node: Any) -> bool:
        stack, steps = [node], 0
        while stack and steps < 512:
            item, steps = stack.pop(), steps + 1
            if isinstance(item, (ast.List, ast.Tuple, ast.Set)):
                stack.extend(item.elts)
            elif isinstance(item, ast.IfExp):             # skip if win32 else []
                stack.extend((item.body, item.orelse))
            elif isinstance(item, ast.BinOp):             # [integration] + [skip]
                stack.extend((item.left, item.right))
            elif _PY_SKIP_NAME.fullmatch(dotted_last(item) or ""):
                return True
        return False

    def is_false(value: Any) -> bool:
        return isinstance(value, ast.Constant) and value.value is False

    def flat(body: list[Any]) -> list[Any]:
        """Statements of a module/class body, including those nested in
        if/try/with/for blocks (never inside functions or classes)."""
        from collections import deque
        out, stack = [], deque(body)
        while stack:
            stmt = stack.popleft()
            out.append(stmt)
            nested = []
            for field in ("body", "orelse", "finalbody"):
                if isinstance(stmt, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.AsyncWith, ast.AsyncFor)) \
                        and isinstance(getattr(stmt, field, None), list):
                    nested.extend(getattr(stmt, field))
            if isinstance(stmt, ast.Try):
                outer = guarded.get(id(stmt), "")
                for handler in stmt.handlers:     # except ImportError -> except Exception is a wider skip
                    text = (outer + " " + guard_text(handler)).strip()[:2000]
                    for n in handler.body:
                        guarded[id(n)] = text
                    stack.extend(handler.body)
            if isinstance(stmt, ast.Match):
                outer = guarded.get(id(stmt), "")
                subject = guard_text(stmt)       # once per match, not per case (linear)
                for case in stmt.cases:          # match sys.platform: case "win32": pytest.skip(...)
                    text = (outer + " " + subject + " " + guard_text(case)).strip()[:2000]
                    for n in case.body:
                        guarded[id(n)] = text
                    stack.extend(case.body)
                continue
            if nested:
                outer = guarded.get(id(stmt), "")
                own = guard_text(stmt)
                if outer or own:
                    orelse = {id(n) for n in getattr(stmt, "orelse", None) or ()} \
                        if isinstance(stmt, (ast.If, ast.While)) else set()
                    for n in nested:
                        branch = ("else of " + own) if id(n) in orelse else own
                        guarded[id(n)] = (outer + " " + branch).strip()[:2000]
            stack.extend(nested)
        return out

    def clip(node: Any) -> str:
        """Source text of a condition; when long, a prefix plus a digest of
        the WHOLE text, so a change anywhere changes the signature."""
        full = ast.unparse(node)
        return full if len(full) <= 160 else f"{full[:120]}…#{hashlib.sha256(full.encode()).hexdigest()[:12]}"

    guarded: dict[int, str] = {}          # statement id -> the conditions it runs under
    inner_boolops: set[int] = set()       # and/or nested in another and/or

    def guard_text(node: Any) -> str:
        if isinstance(node, (ast.If, ast.While)):
            return "if " + clip(node.test) + ";"
        if isinstance(node, ast.IfExp):
            return "ifexp " + clip(node.test) + ";"
        if isinstance(node, ast.BoolOp):
            # The whole condition, once per outermost and/or (nested ones are
            # covered by it, so the walk stays linear); long text keeps a digest.
            for value in node.values:
                if isinstance(value, ast.BoolOp):
                    inner_boolops.add(id(value))
            if id(node) in inner_boolops:
                return ""
            full = ast.unparse(node)
            text = full if len(full) <= 200 else f"{full[:160]}…#{hashlib.sha256(full.encode()).hexdigest()[:12]}"
            return f"cond [{text}];"
        if isinstance(node, ast.Match):
            return "match " + clip(node.subject) + ";"
        if isinstance(node, ast.match_case):
            guard = (" if " + clip(node.guard)) if node.guard is not None else ""
            return "case " + clip(node.pattern) + guard + ";"
        if isinstance(node, ast.Try):
            return "try;"
        if isinstance(node, ast.ExceptHandler):
            return "except " + (clip(node.type) if node.type is not None else "*") + ";"
        return ""

    def operand(node: Any) -> str:
        if isinstance(node, ast.BoolOp):
            inner = ", ".join(dotted_full(v) or type(v).__name__ for v in node.values[:8])
            return f"{type(node.op).__name__.lower()}({inner})"
        if isinstance(node, ast.UnaryOp):
            return "not " + (dotted_full(node.operand) or type(node.operand).__name__)
        if isinstance(node, ast.Compare):
            return clip(node)                      # sys.version_info < (3, 12)
        if isinstance(node, ast.Constant):
            return repr(node.value)[:40]
        return dotted_full(node) or type(node).__name__

    sig_cache: dict[int, str] = {}

    def sig(node: Any, stmt: Any = None) -> str:
        """What exactly disables the test: compared with the accepted
        release, so a widened skip (skipif(win32) -> skip) is new."""
        if id(node) not in sig_cache:     # a chained assignment is rendered once, not per target
            full = ast.unparse(node)
            sig_cache[id(node)] = full if len(full) <= 200 else \
                f"{full[:160]}…#{hashlib.sha256(full.encode()).hexdigest()[:12]}"
        text = sig_cache[id(node)]
        if stmt is not None and guarded.get(id(stmt)):
            return f"under [{guarded[id(stmt)]}]: {text}"    # widening the guard changes the signature
        return text

    def target_names(stmt: Any) -> list[Any]:
        if isinstance(stmt, ast.Assign):
            return stmt.targets
        if isinstance(stmt, ast.AugAssign) or (isinstance(stmt, ast.AnnAssign) and stmt.value is not None):
            return [stmt.target]           # `test_x: Callable` alone binds nothing
        return []

    def skip_chain(node: Any) -> bool:
        """importorskip(...), also reached through .attr / [i] / (...):
        Client = pytest.importorskip("fast").Client"""
        stack, steps = [node], 0
        while stack and steps < 256:
            node, steps = stack.pop(), steps + 1
            if isinstance(node, ast.Call):
                if runner_skip_call(node):
                    return True
                stack.append(node.func)
            elif isinstance(node, (ast.Attribute, ast.Subscript)):
                stack.append(node.value)
            elif isinstance(node, ast.BoolOp):
                stack.extend(node.values)        # win and pytest.skip(..., allow_module_level=True)
            elif isinstance(node, ast.IfExp):
                stack.extend((node.body, node.orelse))
        return False

    def marks_skip(body: list[Any], local: dict[str, list[tuple[int, Any]]] | None = None) -> set[str]:
        found: set[str] = set()
        for stmt in flat(body):
            if isinstance(stmt, ast.Raise) and stmt.exc is not None and \
                    _PY_SKIP_NAME.fullmatch(dotted_last(stmt.exc) or ""):
                found.add(sig(stmt, stmt))   # raise unittest.SkipTest(...) at module / class level
            for target in target_names(stmt):
                if isinstance(target, ast.Name) and target.id == "pytestmark":
                    if skip_named(stmt.value):
                        found.add(sig(stmt, stmt))
                    marks = stmt.value.elts if isinstance(stmt.value, (ast.List, ast.Tuple)) else [stmt.value]
                    found |= param_skips(marks, local)   # pytestmark = pytest.mark.parametrize(...)
                if isinstance(target, ast.Name) and target.id == "__test__" and is_false(stmt.value):
                    found.add(sig(stmt, stmt))
            value = getattr(stmt, "value", None)
            if isinstance(stmt, ast.Expr) and isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) \
                    and isinstance(value.func.value, ast.Name) and value.func.value.id == "pytestmark" \
                    and value.func.attr in ("append", "extend", "insert") and any(skip_named(a) for a in value.args):
                found.add(sig(stmt, stmt))   # pytestmark.append(pytest.mark.skip(...))
            if isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign)) and skip_chain(value):
                found.add(sig(stmt, stmt))   # pytest.skip(..., allow_module_level=True) / pd = importorskip(..)
        return found

    def collected(cls: Any) -> bool:
        """pytest collects Test* classes; unittest collects TestCase subclasses."""
        unittest_case = any("TestCase" in dotted_last(b) for b in cls.bases)
        if unittest_case:
            return True
        has_init = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in ("__init__", "__new__")
                       for n in cls.body)
        if has_init:
            return False                  # pytest never collects a class with __init__, even with __test__
        if any(isinstance(n, (ast.Assign, ast.AnnAssign))
               and any(isinstance(t, ast.Name) and t.id == "__test__"
                       for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))
               and isinstance(n.value, ast.Constant) and n.value.value is True for n in cls.body):
            return True                   # explicit __test__ = True / __test__: bool = True
        for d in cls.decorator_list:
            if dotted_last(d) in ("dataclass", "define", "frozen", "attrs", "s"):
                init = next((k.value for k in getattr(d, "keywords", ()) if k.arg == "init"), None)
                if not is_false(init):
                    return False          # @dataclass / attrs generate __init__: pytest skips the class
        has_init = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in ("__init__", "__new__")
                       for n in cls.body)
        return cls.name.startswith("Test") and not has_init    # pytest skips classes with __init__

    def param_skips(decorators: list[Any], local: dict[str, list[tuple[int, Any]]] | None = None) -> set[str]:
        """parametrize with a skipped case (pytest.param(..., marks=skip),
        also via a module-level case list) or with no cases at all."""
        found: set[str] = set()
        for decorator in decorators:
            if dotted_last(decorator) != "parametrize" or not isinstance(decorator, ast.Call):
                continue
            values = decorator.args[1] if len(decorator.args) > 1 else next(
                (k.value for k in decorator.keywords if k.arg == "argvalues"), None)
            names = decorator.args[0] if decorator.args else next(
                (k.value for k in decorator.keywords if k.arg == "argnames"), None)
            label = clip(names) if names is not None else "?"
            if isinstance(values, ast.Name) and (values.id in (local or {}) or values.id in module_values):
                values = value_at(values.id, decorator.lineno, local)
            if isinstance(values, (ast.List, ast.Tuple)) and not values.elts:
                found.add(f"parametrize {label} with no cases")
            found |= param_marks(decorator, label)
            lists = {}
            for n in ast.walk(decorator):
                if isinstance(n, ast.Name) and (n.id in (local or {}) or n.id in module_values):
                    value = value_at(n.id, decorator.lineno, local)   # the binding the decorator sees
                    lists[id(value)] = value
            for key, value in lists.items():       # each case list (node) read once, whatever the label
                if key not in param_cache:
                    param_cache[key] = param_marks(value, "")
                found |= {labelled(token, label) for token in param_cache[key]}
        return found

    param_cache: dict[int, set[str]] = {}

    def labelled(token: str, label: str) -> str:
        """param-cases:<digest> for the list, keyed by the argument names
        too, so stacked parametrizations over one list are told apart."""
        digest = token[len("param-cases:"):]
        key = hashlib.sha256(f"{label}\n{digest}".encode()).hexdigest()[:16]
        if key not in case_sets:
            case_labels[key] = (label, digest)
            case_sets[key] = case_sets[digest]
        return f"param-cases:{key}"

    case_labels: dict[str, tuple[str, str]] = {}
    case_sets: dict[str, frozenset[str]] = {}

    def param_marks(source: Any, label: str) -> set[str]:
        """One token per case list (merging stays O(1) per use); its skipped
        cases are kept once in `case_sets`, so the release comparison can
        tell a re-enabled case (fewer skips) from a newly skipped one."""
        cases = frozenset(f"{label}: {case_text(sub)}" for sub in ast.walk(source) if isinstance(sub, ast.Call)
                          and dotted_last(sub) == "param"
                          and any(k.arg == "marks" and skip_named(k.value) for k in sub.keywords))
        if not cases:
            return set()
        digest = hashlib.sha256("\n".join(sorted(cases)).encode()).hexdigest()[:16]
        case_sets[digest] = cases
        return {f"param-cases:{digest}"}

    def case_text(node: Any) -> str:
        full = ast.unparse(node)
        return full if len(full) <= 160 else f"{full[:120]}…#{hashlib.sha256(full.encode()).hexdigest()[:12]}"

    def value_at(named: str, line: int, local: dict[str, list[tuple[int, Any]]] | None = None) -> Any:
        import bisect
        bindings = (local or {}).get(named) or module_values[named]
        at = bisect.bisect_left(bindings, line, key=lambda b: b[0])     # bindings are in line order
        return bindings[at - 1][1] if at else bindings[-1][1]

    def find(body: list[Any], enclosing_skip: frozenset[str]) -> tuple[Any, frozenset[str], bool] | None:
        """The binding Python ends up with: the LAST definition in a scope,
        unless rebound or disabled afterwards (`test_a = ...`,
        `test_a.__test__ = False`) -> (node, skipped, rebound)."""
        hit = None
        statements = flat(body)
        # One pass (linear): where each name is last defined / rebound, and
        # which names get `X.__test__ = False` afterwards.
        last_def: dict[str, int] = {}
        last_bind: dict[str, int] = {}
        test_off: dict[str, int] = {}
        member_gone: dict[str, int] = {}
        member_off: dict[str, tuple[int, str]] = {}
        class_marks: dict[str, tuple[int, str]] = {}
        for position, stmt in enumerate(statements):
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                last_def[stmt.name] = position
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    last_bind[alias.asname or alias.name.split(".")[0]] = position
            for target in target_names(stmt) + (stmt.targets if isinstance(stmt, ast.Delete) else []):
                if isinstance(target, ast.Name):
                    last_bind[target.id] = position     # rebound or `del Name`
                elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and \
                        target.attr == "__test__" and is_false(getattr(stmt, "value", None)):
                    test_off[target.value.id] = position
                elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and \
                        target.attr == "pytestmark" and skip_named(getattr(stmt, "value", None)):
                    class_marks[target.value.id] = (position, sig(stmt, stmt))   # TestA.pytestmark = skip
                elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and \
                        target.attr == name:
                    member_gone[target.value.id] = position   # del TestA.test_a / TestA.test_a = None
                elif isinstance(target, ast.Attribute) and target.attr == "__test__" and \
                        isinstance(target.value, ast.Attribute) and target.value.attr == name and \
                        isinstance(target.value.value, ast.Name) and is_false(getattr(stmt, "value", None)):
                    member_off[target.value.value.id] = (position, sig(stmt, stmt))   # TestA.test_a.__test__ = False
                elif isinstance(target, ast.Attribute) and target.attr == "pytestmark" and \
                        isinstance(target.value, ast.Attribute) and target.value.attr == name and \
                        isinstance(target.value.value, ast.Name) and skip_named(getattr(stmt, "value", None)):
                    member_off[target.value.value.id] = (position, sig(stmt, stmt))   # .pytestmark = [skip]
        for position, node in enumerate(statements):
            if isinstance(node, ast.ClassDef):
                if last_def.get(node.name) != position or last_bind.get(node.name, -1) > position \
                        or member_gone.get(node.name, -1) > position:
                    continue                      # replaced later, or the test removed from it
                if id(node) not in relevant:
                    continue                      # holds no definition of the test
                extra = {sig(d) for d in node.decorator_list if skip_named(d)} \
                    | marks_skip(node.body, bindings_of(node.body)) | param_skips(node.decorator_list)
                if test_off.get(node.name, -1) > position:
                    extra.add(f"{node.name}.__test__ = False")
                if class_marks.get(node.name, (-1, ""))[0] > position:
                    extra.add(class_marks[node.name][1])
                if member_off.get(node.name, (-1, ""))[0] > position:
                    extra.add(member_off[node.name][1])      # what exactly disabled the method
                if not collected(node):
                    decorators = ", ".join(sig(d) for d in node.decorator_list)
                    extra.add(f"class {node.name} is not collected [{decorators}]")   # TestExport -> ExportHelper
                if guarded.get(id(node)):
                    extra.add(f"class {node.name} defined under [{guarded[id(node)]}]")
                inner = find(node.body, enclosing_skip | extra if extra else enclosing_skip)
                if inner:
                    hit = inner
        last, skipped, rebound = None, enclosing_skip, False
        for stmt in statements:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name:
                last, skipped, rebound = stmt, enclosing_skip, False
                if guarded.get(id(stmt)):        # def under `if sys.version_info >= (3, 12):`
                    skipped = skipped | {f"defined under [{guarded[id(stmt)]}]"}
            elif last is not None and isinstance(stmt, ast.Delete) and any(
                    isinstance(t, ast.Name) and t.id == name for t in stmt.targets):
                last = None                         # `del test_a`: no longer collected
            elif last is not None and isinstance(stmt, (ast.Import, ast.ImportFrom)) and any(
                    (alias.asname or alias.name.split(".")[0]) == name for alias in stmt.names):
                last = None                         # `from app import test_export`: another object now
            elif last is not None:
                for target in target_names(stmt):
                    if isinstance(target, ast.Name) and target.id == name:
                        value = getattr(stmt, "value", None)
                        wraps = isinstance(value, ast.Call) and any(
                            isinstance(n, ast.Name) and n.id == name for n in ast.walk(value))
                        if skip_named(value):
                            skipped = skipped | {sig(stmt, stmt)}
                        elif wraps:
                            rebound = True          # test_a = wrap(test_a): still a test, assertions unknown
                        else:
                            last = None             # test_a = None: no longer collected
                            break
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and \
                            target.value.id == name and target.attr == "pytestmark" and \
                            skip_named(getattr(stmt, "value", None)):
                        skipped = skipped | {sig(stmt, stmt)}   # test_export.pytestmark = [skip]
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and \
                            target.value.id == name and target.attr == "__test__" and is_false(stmt.value):
                        skipped = skipped | {sig(stmt, stmt)}
        if last is not None:
            return last, skipped, rebound
        return hit

    def bindings_of(body: list[Any]) -> dict[str, list[tuple[int, Any]]]:
        values: dict[str, list[tuple[int, Any]]] = {}
        for stmt in flat(body):
            for t in target_names(stmt):
                if isinstance(t, ast.Name) and getattr(stmt, "value", None) is not None:
                    values.setdefault(t.id, []).append((stmt.lineno, stmt.value))
        for entries in values.values():
            entries.sort(key=lambda b: b[0])
        return values

    module_values = bindings_of(tree.body)
    # Classes that (transitively) hold a definition of `name`: only those
    # are searched, so unrelated classes never copy inherited skips (linear).
    parents: dict[int, Any] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    relevant: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            up = parents.get(id(node))
            while up is not None and id(up) not in relevant:
                relevant.add(id(up))
                up = parents.get(id(up))
    hit = find(tree.body, frozenset(marks_skip(tree.body)))
    if hit is None:
        return {"found": False, "skipped": False, "asserts": 0}
    func, inherited, rebound = hit
    skipped = set(inherited)
    skipped |= {sig(d) for d in func.decorator_list if skip_named(d)}
    skipped |= {"turned into a fixture: " + sig(d) for d in func.decorator_list if dotted_last(d) == "fixture"}
    owner = parents.get(id(func))
    while owner is not None and not isinstance(owner, (ast.ClassDef, ast.Module)):
        owner = parents.get(id(owner))
    local = bindings_of(owner.body) if isinstance(owner, ast.ClassDef) else None
    skipped |= param_skips(func.decorator_list, local)          # class-local CASES too
    # Statements of the body under a condition (if/try/while/match, a
    # conditional expression or and/or): one linear pass.
    walk_stack = [(child, "") for child in ast.iter_child_nodes(func)]
    while walk_stack:
        node, cond = walk_stack.pop()
        if cond:
            guarded[id(node)] = cond
        own = guard_text(node)
        inner = ((cond + " " + own).strip() if own else cond)[:2000]   # bounded text, linear walk
        if isinstance(node, (ast.If, ast.While, ast.IfExp)):
            # the else branch is a different condition: moving a skip from
            # `if win:` to its `else:` is a new skip
            other = ((cond + " else of " + own).strip())[:2000]
            orelse = node.orelse if isinstance(node.orelse, list) else [node.orelse]
            walk_stack.append((node.test, cond))
            walk_stack.extend((child, inner) for child in (node.body if isinstance(node.body, list) else [node.body]))
            walk_stack.extend((child, other) for child in orelse)
            continue
        walk_stack.extend((child, inner) for child in ast.iter_child_nodes(node))
    asserts = 0
    for node in ast.walk(func):
        if isinstance(node, ast.Assert):
            asserts += 1
        elif isinstance(node, ast.Call):
            callee = node.func.attr if isinstance(node.func, ast.Attribute) else \
                node.func.id if isinstance(node.func, ast.Name) else ""
            if _PY_ASSERT_CALL.match(callee or ""):
                asserts += 1
            elif runner_skip_call(node):
                skipped.add(sig(node, node))
        elif isinstance(node, ast.Raise) and node.exc is not None and \
                _PY_SKIP_NAME.fullmatch(dotted_last(node.exc) or ""):
            skipped.add(sig(node, node))              # raise unittest.SkipTest(...)
    if rebound:
        asserts = 0                                   # the name no longer refers to this test
    cases: dict[str, list[str] | None] = {}
    budget = MAX_SKIP_CASES
    for key in sorted(skipped):
        if key.startswith("param-cases:"):
            digest = key[len("param-cases:"):]
            label = case_labels.get(digest, ("", ""))[0]
            group = case_sets[digest]
            if len(group) > budget:
                cases[digest] = None             # too many to list: compared by digest (a change is flagged)
                continue
            budget -= len(group)
            cases[digest] = sorted((f"{label}: {case}" if label else case) for case in group)
    return {"found": True, "skipped": bool(skipped), "asserts": asserts, "skip_sig": sorted(skipped),
            "skip_cases": cases}


def _test_info(text: str, path: str | None, name: str | None) -> dict[str, Any]:
    """found / skipped / assertion count for an inventoried test: exact for
    Python (syntax tree), lexical heuristics for other languages."""
    if not text or not name:
        return {"found": False, "skipped": False, "asserts": 0}
    if str(path or "").endswith(".py"):
        info = _py_test_info(text, name)
        if info is not None:
            return info
    block = _test_block(text, name)
    if block is None:
        return {"found": False, "skipped": False, "asserts": 0}
    code = _code_lines(block)
    return {"found": True, "skipped": bool(_SKIP.search(code)) or _module_skipped(text),
            "asserts": len(_ASSERT.findall(code))}


_JS_LINE_COMMENT = re.compile(r"(?:^|(?<=\s))//.*$")


def _code_lines(block: str) -> str:
    """The block without full-line comments: a commented-out assertion or
    skip decorator counts for nothing."""
    return "\n".join(_JS_LINE_COMMENT.sub("", line) for line in block.split("\n") if not _is_comment(line.strip()))


_PYTESTMARK = re.compile(r"^([ \t]*+)pytestmark[ \t]*+=", re.M)


def _statement(text: str, start: int, limit: int = 50) -> str:
    """The (possibly multi-line, bracketed) statement starting at `start`."""
    out, pos, balance = [], start, 0
    for _ in range(limit):
        line, nxt = _line_at(text, pos)
        out.append(line)
        balance -= _balance(line)
        if balance <= 0 or nxt > len(text):
            break
        pos = nxt
    return "\n".join(out)


def _module_skipped(text: str) -> bool:
    if _FILE_SKIP.search(_code_lines(text)):
        return True
    for m in _PYTESTMARK.finditer(text):
        if not m.group(1) and re.search(r"\b(?:skip|xfail)", _statement(text, m.start())):
            return True       # module-level pytestmark, any layout
    return False


def _test_block(text: str, name: str) -> str | None:
    """The named test's source: its decorator group, its declaration and
    body (structure-aware, no length cap), plus the headers of enclosing
    classes / describes so a skip there counts."""
    index = _find_test(text, name)
    if index < 0:
        return None
    line_start = text.rfind("\n", 0, index) + 1
    start = _decorator_start(text, line_start)
    end = _block_end(text, line_start)
    headers = _enclosing_headers(text, line_start)
    return "\n".join([*headers, text[start:end]])


_CALL_OPEN = re.compile(r"\b(?:x|f)?(?:it|test|describe|context|specify)(?:\.\w++)*+[ \t]*+\([ \t]*+$")
_DECL_PREFIX = re.compile(r"\b(?:def|fun|func|fn|void|function|sub|proc)[ \t]++[`\"']?$")


def _find_test(text: str, name: str) -> int:
    """Index of the named test's declaration: the name must start at a
    word boundary (`disabled_test_x` is not `test_x`) and, for an identifier,
    end at one; mentions in comments never count (a commented-out test is
    removed); a declaration line is preferred over any other mention."""
    identifier = bool(re.fullmatch(r"\w+", name))
    first, pos, seen = -1, 0, 0
    while seen < 1000:
        index = text.find(name, pos)
        if index < 0:
            break
        seen += 1
        pos = index + 1
        before = text[index - 1] if index else ""
        after = text[index + len(name)] if index + len(name) < len(text) else ""
        if (before and (before.isalnum() or before == "_")) or \
                (identifier and after and (after.isalnum() or after == "_")):
            continue
        line_start = text.rfind("\n", 0, index) + 1
        if _is_comment(text[line_start:index].strip() or text[line_start:index + 1].strip()):
            continue
        quoted = bool(before) and before in "\"'`"
        if _DECL_PREFIX.search(text[line_start:index]):
            return index                     # def/fun/func/void name, fun `title`(); a mention never counts
        if quoted:
            prefix = text[line_start:index - 1]
            call, at = _CALL_OPEN.search(prefix), line_start
            if call is None and not prefix.strip() and line_start:
                # test(\n  "title", ...): the call on the line above is the declaration
                at = text.rfind("\n", 0, line_start - 1) + 1
                call = _CALL_OPEN.search(text[at:line_start - 1])
            if call:
                if after == before:
                    return at + call.start()          # test("title", ...): exact title
                if first < 0:
                    first = at + call.start()         # the inventory names a prefix of the title
    # A title only counts as the first argument of a test call, and an
    # identifier only on a declaration: a mere mention (expect("album")) is not the test.
    return first


def _qa_names_candidate(repo_root: str | Path, ref: str, head_sha: str, inventory_path: str) -> bool:
    """QA evidence counts only for this exact code: its ref is the candidate,
    or a commit whose sole difference from the candidate is the inventory
    file that records the QA itself."""
    import subprocess
    if not re.fullmatch(r"[0-9a-f]{7,40}", ref or ""):
        return False
    if head_sha.startswith(ref):
        return True
    try:
        done = subprocess.run(["git", "-C", str(repo_root), "diff", "--name-only", ref, head_sha],
                              capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return False
    return done.returncode == 0 and done.stdout.split() == [inventory_path]


def check_candidate(repo_root: str | Path, base_ref: str, head_ref: str, *,
                    approved_retirements: dict[str, str] | None = None,
                    budget_seconds: float = 120.0) -> dict[str, Any]:
    """Compare a candidate with the LAST ACCEPTED release's own inventory.

    The base inventory is the contract: entries the candidate deleted from
    its inventory, tests it removed/skipped/weakened, behavior markers it
    removed or disabled, spec rows it dropped, and QA evidence it lacks are
    all flagged even when the candidate's own suite is green. Only an
    explicit, approved retirement exempts a feature; deletion approval is
    never inferred."""
    approved_retirements = approved_retirements or {}
    # Refs are resolved to commit SHAs once; every read uses the SHA. An
    # unresolvable ref or any read failure is an error, never a verdict
    # that features were removed.
    base_sha, head_sha = git_rev(repo_root, base_ref), git_rev(repo_root, head_ref)
    for label, ref, sha in (("BASE", base_ref, base_sha), ("HEAD", head_ref, head_sha)):
        if sha is None:
            return {"error": f"{label}_REF_UNRESOLVED", "ref": ref, "findings": [], "withheld": []}
    try:
        return _check_candidate(repo_root, base_ref, base_sha, head_sha, approved_retirements,
                                time.monotonic() + budget_seconds)
    except _BudgetExceeded:
        return {"error": "CHECK_BUDGET_EXCEEDED", "findings": [], "withheld": []}
    except (GitReadError, ValueError, KeyError, TypeError) as exc:
        return {"error": "CHECK_FAILED", "detail": redact(str(exc))[:300], "findings": [], "withheld": []}


MAX_INVENTORY_FEATURES, MAX_ITEMS_PER_FEATURE = 500, 200


class _BudgetExceeded(Exception):
    pass


def _GIT_SHOW(root: str | Path, sha: str, path: str) -> str | None:  # noqa: N802 -- late-bound for tests
    return git_show(root, sha, path)


def _check_candidate(repo_root: str | Path, base_ref: str, base_sha: str, head_sha: str,
                     approved_retirements: dict[str, str], deadline: float) -> dict[str, Any]:
    cache: dict[tuple[str, str], str | None] = {}

    def git_show(root: str | Path, sha: str, path: str) -> str | None:   # noqa: F811 -- budgeted reader
        if time.monotonic() > deadline:
            raise _BudgetExceeded()
        if (sha, path) not in cache:
            cache[(sha, path)] = _GIT_SHOW(root, sha, path)
        return cache[(sha, path)]

    manifest_text = git_show(repo_root, base_sha, MANIFEST_PATH)
    if manifest_text is None:
        return {"error": "BASE_MANIFEST_MISSING", "findings": [], "withheld": []}
    manifest = json.loads(manifest_text)
    inventory_path = manifest.get("inventory")
    base_inv = json.loads(git_show(repo_root, base_sha, inventory_path) or "{}") if inventory_path else {}
    if base_inv.get("schema") != INVENTORY_SCHEMA:
        return {"error": "BASE_INVENTORY_MISSING", "findings": [], "withheld": []}
    if len(base_inv.get("features") or {}) > MAX_INVENTORY_FEATURES:
        return {"error": "INVENTORY_TOO_LARGE", "findings": [], "withheld": []}
    head_inv = json.loads(git_show(repo_root, head_sha, inventory_path) or "{}")
    head_features = head_inv.get("features") or {}
    base_spec = parse_feature_matrix(git_show(repo_root, base_sha, manifest["spec"]) or "", manifest["feature_prefix"])
    head_spec = parse_feature_matrix(git_show(repo_root, head_sha, manifest["spec"]) or "", manifest["feature_prefix"])
    base_ref_label = base_ref
    base_ref = base_sha
    for fid, feature in (base_inv.get("features") or {}).items():
        disabling = sum(len(m.get("disabled_if") or []) if isinstance(m.get("disabled_if"), list) else 1
                        for m in feature.get("markers") or [] if isinstance(m, dict))
        if len(feature.get("tests") or []) > MAX_ITEMS_PER_FEATURE or \
                len(feature.get("markers") or []) > MAX_ITEMS_PER_FEATURE or disabling > MAX_ITEMS_PER_FEATURE:
            return {"error": "INVENTORY_TOO_LARGE", "feature_id": fid, "findings": [], "withheld": []}
    findings: list[dict[str, Any]] = []
    retired: dict[str, str] = {}
    for fid, feature in sorted((base_inv.get("features") or {}).items()):
        if time.monotonic() > deadline:
            raise _BudgetExceeded()
        if fid in approved_retirements:
            retired[fid] = approved_retirements[fid]
            continue
        owner = feature.get("owner") or UNKNOWN

        def flag(kind: str, item: str, detail: dict[str, Any]) -> None:
            findings.append({"kind": kind, "feature_id": fid, "item": item, "route_to": owner,
                             "detail": {**detail, "expected": redact(str(feature.get("expected") or ""))[:300],
                                        "base": base_ref_label, "base_sha": base_sha, "head": head_sha}})

        if fid not in head_features:
            flag("INVENTORY_ENTRY_REMOVED", "inventory", {"why": "the candidate dropped this feature's "
                                                          "inventory entry"})
        if fid in base_spec:
            row = head_spec.get(fid)
            status = re.sub(r"[*_`~\[\]()]+", "", row.status_text if row else "").strip().upper()
            if row is None or status.startswith(("DEPRECATED", "RETIRED", "REMOVED", "DISABLED")):
                flag("FEATURE_REMOVED_UNAPPROVED", "spec", {"base_status": base_spec[fid].status_text,
                                                            "head_status": row.status_text if row else None})
        for test in feature.get("tests") or []:
            path, name = test.get("path"), test.get("name")
            item = f"test:{path}::{name}"
            base_text = git_show(repo_root, base_ref, path) or ""
            head_text = git_show(repo_root, head_sha, path) or ""
            base_info = _test_info(base_text, path, name)
            if not base_info["found"]:
                # The accepted release itself does not resolve this entry: the
                # inventory is wrong, never a "removed" verdict on the candidate.
                flag("INVENTORY_ITEM_UNRESOLVED", item, {"test": test, "why": "not found in the accepted "
                                                         "release; fix the inventory entry"})
                continue
            head_info = _test_info(head_text, path, name)
            if not head_info["found"]:
                flag("TEST_REMOVED", item, {"test": test})
                continue
            widened = set(head_info.get("skip_sig") or ()) - set(base_info.get("skip_sig") or ())
            base_cases = {case for group in (base_info.get("skip_cases") or {}).values() for case in group or ()}
            for token in [t for t in widened if t.startswith("param-cases:")]:
                # a case list that only lost skips (a case re-enabled) is not new
                listed = (head_info.get("skip_cases") or {}).get(token[len("param-cases:"):])
                if listed is not None and set(listed) <= base_cases:
                    widened.discard(token)
            if head_info["skipped"] and (not base_info["skipped"] or widened):
                # Newly skipped against the accepted release (a skip the
                # release already had, e.g. skipif(win32), was accepted then);
                # a changed/added skip (skipif(win32) -> skip) is new.
                flag("TEST_SKIPPED", item, {"test": test, "new_skip": sorted(widened)[:3]})
            if head_info["asserts"] < base_info["asserts"]:
                flag("TEST_WEAKENED", item, {"test": test, "base_assertions": base_info["asserts"],
                                             "head_assertions": head_info["asserts"]})
        for marker in feature.get("markers") or []:
            path, needle = marker.get("path"), marker.get("contains")
            item = f"marker:{path}::{needle}"
            text = git_show(repo_root, head_sha, path)
            if text is None or not needle or needle not in text:
                flag("BEHAVIOR_REMOVED", item, {"marker": marker})
            elif marker.get("disabled_if"):
                # Literal substrings only (no user regex: bounded CPU).
                needles = marker["disabled_if"]
                needles = [needles] if isinstance(needles, str) else list(needles)
                if any(isinstance(n, str) and n and n in text for n in needles):
                    flag("BEHAVIOR_DISABLED", item, {"marker": marker})
        if feature.get("qa_required"):
            qa = (head_inv.get("qa_evidence") or {}).get(fid) or {}
            ref = str(qa.get("ref") or "")
            if not _qa_names_candidate(repo_root, ref, head_sha, inventory_path):
                flag("MISSING_QA_EVIDENCE", "qa", {"qa_evidence": qa or None,
                                                   "why": "QA evidence must name this exact candidate"})
    return {"base": base_ref_label, "base_sha": base_sha, "head": head_sha, "findings": findings, "retired": retired,
            "withheld": sorted({f["feature_id"] for f in findings}),
            "checked_features": len(base_inv.get("features") or {})}


# ---------------------------------------------------------------------------
# Store (single writer)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    source TEXT NOT NULL,
    request_key TEXT NOT NULL,
    task_ref TEXT,
    parent_ref TEXT NOT NULL,
    owner TEXT NOT NULL,
    target TEXT NOT NULL,
    repo TEXT NOT NULL,
    feature_ids TEXT NOT NULL,
    intended_behavior TEXT NOT NULL,
    impact TEXT NOT NULL,
    tokens TEXT NOT NULL,
    change_kind TEXT NOT NULL,
    approvals TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    request_preview TEXT NOT NULL,
    state TEXT NOT NULL,
    duplicate_of TEXT,
    overlaps TEXT NOT NULL DEFAULT '[]',
    started_at REAL,
    completed_at REAL,
    outcome TEXT,
    evidence TEXT NOT NULL DEFAULT '{}',
    evaluated_at REAL,
    eval_attempts INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    change_labels TEXT NOT NULL DEFAULT '["unknown"]',
    rev INTEGER NOT NULL DEFAULT 0,
    matched_at REAL,
    UNIQUE (source, request_key)
);
CREATE INDEX IF NOT EXISTS idx_intents_task ON intents(task_ref);
CREATE INDEX IF NOT EXISTS idx_intents_open ON intents(state, repo);
CREATE TABLE IF NOT EXISTS intent_requests (
    intent_id TEXT NOT NULL,
    source TEXT NOT NULL,
    request_key TEXT NOT NULL,
    task_ref TEXT,
    received_at REAL NOT NULL,
    request_preview TEXT NOT NULL,
    receipt_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL DEFAULT 'intake',
    request_sha256 TEXT,
    PRIMARY KEY (source, request_key)
);
CREATE TABLE IF NOT EXISTS criteria (
    criterion_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    sha TEXT NOT NULL,
    text TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'active',
    retired_ref TEXT,
    UNIQUE (intent_id, sha)
);
CREATE TABLE IF NOT EXISTS settlements (
    task_ref TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    completed_at REAL NOT NULL,
    reason TEXT NOT NULL,
    recorded_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS orphans (
    orphan_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    request_sha TEXT NOT NULL,
    amends TEXT NOT NULL,
    task_ref TEXT,
    request_preview TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    criteria TEXT NOT NULL,
    created_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    UNIQUE (source, request_sha)
);
CREATE TABLE IF NOT EXISTS retirements (
    repo TEXT NOT NULL,
    feature_id TEXT NOT NULL,
    approval_ref TEXT NOT NULL,
    by TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (repo, feature_id)
);
CREATE TABLE IF NOT EXISTS releases (
    repo TEXT NOT NULL,
    ref TEXT NOT NULL,
    accepted_at REAL NOT NULL,
    accepted_by TEXT NOT NULL,
    PRIMARY KEY (repo, ref)
);
CREATE TABLE IF NOT EXISTS findings (
    finding_key TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    action TEXT NOT NULL,
    intent_id TEXT,
    task_ref TEXT,
    feature_id TEXT,
    repo TEXT,
    detail TEXT NOT NULL,
    state TEXT NOT NULL,
    dispatched_ref TEXT
);
CREATE INDEX IF NOT EXISTS idx_findings_state ON findings(state, kind);
CREATE TABLE IF NOT EXISTS cursors (
    name TEXT PRIMARY KEY,
    position TEXT NOT NULL,
    updated_at REAL NOT NULL
);
-- Task rows already traced at a given version (the daily sweep's ledger).
CREATE TABLE IF NOT EXISTS seen (
    source TEXT NOT NULL,
    ref TEXT NOT NULL,
    row_updated_at REAL NOT NULL,
    PRIMARY KEY (source, ref)
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    status TEXT NOT NULL,
    scanned INTEGER NOT NULL DEFAULT 0,
    findings_new INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS lease (
    name TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL
);
"""


#: Busy timeout for every store transaction. SpecGuard sits beside ingress
#: and the supervisor tick, so a locked store costs at most this, then the
#: caller's fault guard drops the advisory (the timer reconciles later).
STORE_BUSY_TIMEOUT = 1.5


MAX_FINDING_BYTES = 8000


def _finding_body(detail: dict[str, Any]) -> str:
    """Redacted, and always valid JSON: an oversize detail is replaced by a
    bounded summary instead of being sliced mid-string."""
    safe = redact_obj(detail)
    body = json.dumps(safe, sort_keys=True, ensure_ascii=False, default=str)
    if len(body) <= MAX_FINDING_BYTES:
        return body
    small = {k: (v if len(json.dumps(v, ensure_ascii=False, default=str)) <= 400 else "<truncated>")
             for k, v in safe.items()} if isinstance(safe, dict) else {}
    body = json.dumps({**small, "truncated": True}, sort_keys=True, ensure_ascii=False, default=str)
    return body if len(body) <= MAX_FINDING_BYTES else json.dumps({"truncated": True, "keys": sorted(small)[:50]})


class _LeaseLost(Exception):
    """This run no longer owns the reconcile lease."""


class StewardStore:
    def __init__(self, path: str | Path, *, busy_timeout: float = STORE_BUSY_TIMEOUT) -> None:
        self.busy_timeout = busy_timeout
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
        finally:
            connection.close()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def _tx(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @staticmethod
    def _intent(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        for key in ("feature_ids", "impact", "tokens", "approvals", "overlaps", "evidence", "change_labels"):
            item[key] = json.loads(item[key])
        item["tokens"] = frozenset(item["tokens"])
        return item

    # -- intents -------------------------------------------------------------
    def intent_by_request(self, source: str, request_key: str) -> dict[str, Any] | None:
        with self._tx(write=False) as c:
            row = c.execute("SELECT i.* FROM intent_requests r JOIN intents i ON i.intent_id = r.intent_id "
                            "WHERE r.source = ? AND r.request_key = ?", (source, request_key)).fetchone()
        return self._intent(row)

    def intent_by_task(self, task_ref: str) -> dict[str, Any] | None:
        with self._tx(write=False) as c:
            row = c.execute("SELECT * FROM intents WHERE task_ref = ? ORDER BY created_at LIMIT 1",
                            (task_ref,)).fetchone()
            if row is None:
                row = c.execute("SELECT i.* FROM intent_requests r JOIN intents i ON i.intent_id = r.intent_id "
                                "WHERE r.task_ref = ? LIMIT 1", (task_ref,)).fetchone()
        return self._intent(row)

    def open_intents(self, repo: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT * FROM intents WHERE state = 'open' AND repo = ? "
                             "ORDER BY created_at LIMIT ?", (repo, limit)).fetchall()
        return [self._intent(r) for r in rows]

    def insert_intent(self, record: dict[str, Any], criteria: list[str] | None = None
                      ) -> tuple[dict[str, Any], bool]:
        """Idempotent per (source, request_key): a replay returns the stored
        intent unchanged and records nothing new."""
        with self._tx() as c:
            row = c.execute("SELECT intent_id FROM intent_requests WHERE source = ? AND request_key = ?",
                            (record["source"], record["request_key"])).fetchone()
            if row is not None:
                existing = c.execute("SELECT * FROM intents WHERE intent_id = ?", (row["intent_id"],)).fetchone()
                return self._intent(existing), False
            values = {**record}
            for key in ("feature_ids", "impact", "approvals", "overlaps", "evidence", "change_labels"):
                values[key] = json.dumps(values.get(key) if values.get(key) is not None else
                                         ([] if key != "impact" and key != "evidence" else {}),
                                         sort_keys=True, ensure_ascii=False)
            values["tokens"] = json.dumps(sorted(record["tokens"]))
            columns = ", ".join(values)
            c.execute(f"INSERT INTO intents ({columns}) VALUES ({', '.join('?' * len(values))})",
                      tuple(values.values()))
            c.execute("INSERT INTO intent_requests (intent_id, source, request_key, task_ref, received_at, "
                      "request_preview, receipt_id, version, kind, request_sha256) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'intake', ?)",
                      (record["intent_id"], record["source"], record["request_key"], record.get("task_ref"),
                       record["created_at"], record["request_preview"], "rcp_" + record["intent_id"][4:],
                       record["request_sha256"]))
            self._criteria_tx(c, record["intent_id"], 1, criteria or [], "rcp_" + record["intent_id"][4:],
                              record["created_at"])
            stored = c.execute("SELECT * FROM intents WHERE intent_id = ?", (record["intent_id"],)).fetchone()
        return self._intent(stored), True

    def finish_evaluation(self, intent_id: str, read_rev: int, **fields: Any) -> bool:
        """Commit an evaluation only if nothing that invalidates it (criteria,
        retirement, settlement) changed since it read the intent (`rev`)."""
        with self._tx() as c:
            row = c.execute("SELECT rev FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is None or row["rev"] != read_rev:
                return False
            sets = ", ".join(f"{k} = ?" for k in fields)
            values = [json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)
                      if k in ("evidence", "overlaps", "feature_ids", "impact") else v for k, v in fields.items()]
            c.execute(f"UPDATE intents SET {sets} WHERE intent_id = ?", (*values, intent_id))
        return True

    def update_intent(self, intent_id: str, **fields: Any) -> None:
        if not fields:
            return
        for key in ("evidence", "overlaps", "feature_ids", "impact"):
            if key in fields:
                fields[key] = json.dumps(fields[key], sort_keys=True, ensure_ascii=False)
        fields["updated_at"] = time.time()
        with self._tx() as c:
            c.execute(f"UPDATE intents SET {', '.join(f'{k} = ?' for k in fields)} WHERE intent_id = ?",
                      (*fields.values(), intent_id))

    def add_receipt(self, intent_id: str, *, source: str, request_key: str, task_ref: str | None,
                    preview: str, sha: str, kind: str, now: float,
                    criteria: list[str] | None = None) -> tuple[str | None, int, list[str]]:
        """Record one more request against an intent and bump its version.
        Idempotent per (source, request_key): (None, version) on replay."""
        with self._tx() as c:
            row = c.execute("SELECT receipt_id, version FROM intent_requests WHERE source = ? AND "
                            "request_key = ?", (source, request_key)).fetchone()
            if row is not None:
                return None, row["version"], []
            version = c.execute("SELECT version FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()[0] + 1
            receipt = "rcp_" + uuid.uuid4().hex[:12]
            c.execute("UPDATE intents SET version = ?, updated_at = ? WHERE intent_id = ?", (version, now, intent_id))
            c.execute("INSERT INTO intent_requests (intent_id, source, request_key, task_ref, received_at, "
                      "request_preview, receipt_id, version, kind, request_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (intent_id, source, request_key, task_ref, now, preview, receipt, version, kind, sha))
            added = self._criteria_tx(c, intent_id, version, criteria or [], receipt, now)
        return receipt, version, added

    def add_criteria(self, intent_id: str, version: int, items: list[str], receipt_id: str,
                     now: float) -> list[str]:
        """Distinct criteria only (by normalised wording); returns new IDs."""
        with self._tx() as c:
            return self._criteria_tx(c, intent_id, version, items, receipt_id, now)

    @staticmethod
    def _criteria_tx(c: sqlite3.Connection, intent_id: str, version: int, items: list[str], receipt_id: str,
                     now: float) -> list[str]:
        added: list[str] = []
        count = c.execute("SELECT COUNT(*) FROM criteria WHERE intent_id = ?", (intent_id,)).fetchone()[0]
        for text in items:
            sha = criterion_sha(text)
            row = c.execute("SELECT criterion_id, state FROM criteria WHERE intent_id = ? AND sha = ?",
                            (intent_id, sha)).fetchone()
            if row is not None:
                if row["state"] == "retired":
                    # Asked for again explicitly: the obligation is back.
                    c.execute("UPDATE criteria SET state = 'active', retired_ref = NULL, version = ?, "
                              "receipt_id = ? WHERE criterion_id = ?", (version, receipt_id, row["criterion_id"]))
                    added.append(row["criterion_id"])
                continue
            count += 1
            cid = f"{intent_id}.ac{count}"
            c.execute("INSERT INTO criteria (criterion_id, intent_id, version, sha, text, receipt_id, "
                      "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, intent_id, version, sha, text,
                                                                   receipt_id, now))
            added.append(cid)
        if added:
            # New criteria always re-open evaluation, in the same transaction
            # (an evaluation that read the old set cannot close it: see
            # finish_evaluation's version check).
            c.execute("UPDATE intents SET evaluated_at = NULL, eval_attempts = 0, rev = rev + 1 "
                      "WHERE intent_id = ?", (intent_id,))
        return added

    def criteria_of(self, intent_id: str, *, active_only: bool = True) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT * FROM criteria WHERE intent_id = ?" +
                             (" AND state = 'active'" if active_only else "") + " ORDER BY created_at, "
                             "criterion_id", (intent_id,)).fetchall()
        return [dict(r) for r in rows]

    def retire_criterion(self, criterion_id: str, approval_ref: str, now: float) -> bool:
        """An explicit, governed act (release owner / CLI), never inferred."""
        if not approval_refs([approval_ref]):
            raise ValueError("retiring a criterion needs an explicit approval reference")
        with self._tx() as c:
            cur = c.execute("UPDATE criteria SET state = 'retired', retired_ref = ? WHERE criterion_id = ? "
                            "AND state = 'active'", (approval_ref, criterion_id))
            if cur.rowcount == 1:
                c.execute("UPDATE intents SET evaluated_at = NULL, eval_attempts = 0, rev = rev + 1 WHERE "
                          "intent_id = (SELECT intent_id FROM criteria WHERE criterion_id = ?)", (criterion_id,))
        return cur.rowcount == 1

    def record_settlement(self, intent_id: str, task_ref: str, outcome: str, completed_at: float,
                          reason: str, now: float) -> bool:
        """One row per settled task (original or amending); a new or changed
        settlement re-opens evaluation. True when something changed."""
        with self._tx() as c:
            row = c.execute("SELECT outcome, reason FROM settlements WHERE task_ref = ?", (task_ref,)).fetchone()
            if row is not None and row["outcome"] == outcome and row["reason"] == reason:
                return False
            c.execute("INSERT INTO settlements (task_ref, intent_id, outcome, completed_at, reason, recorded_at) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_ref) DO UPDATE SET outcome = excluded.outcome, "
                      "completed_at = excluded.completed_at, reason = excluded.reason, "
                      "recorded_at = excluded.recorded_at", (task_ref, intent_id, outcome, completed_at, reason, now))
            c.execute("UPDATE intents SET evaluated_at = NULL, eval_attempts = 0, rev = rev + 1 WHERE intent_id = ? "
                      "OR intent_id = (SELECT duplicate_of FROM intents WHERE intent_id = ?)", (intent_id, intent_id))
        return True

    def settlements_of(self, intent_id: str) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            # A root intent sees its duplicates' settlements too: evidence a
            # duplicate task delivers counts for the merged criteria.
            rows = c.execute("SELECT * FROM settlements WHERE intent_id = ? OR intent_id IN "
                             "(SELECT intent_id FROM intents WHERE duplicate_of = ?) ORDER BY completed_at, task_ref",
                             (intent_id, intent_id)).fetchall()
        return [dict(r) for r in rows]

    def settlement(self, task_ref: str) -> dict[str, Any] | None:
        with self._tx(write=False) as c:
            row = c.execute("SELECT * FROM settlements WHERE task_ref = ?", (task_ref,)).fetchone()
        return dict(row) if row else None

    def add_orphan(self, *, source: str, request_key: str, amends: str, task_ref: str | None, preview: str,
                   sha: str, criteria: list[str], now: float) -> tuple[str, bool]:
        key_sha = hashlib.sha256(f"{source}\x00{request_key}".encode()).hexdigest()[:32]
        with self._tx() as c:
            row = c.execute("SELECT orphan_id FROM orphans WHERE source = ? AND request_sha = ?",
                            (source, key_sha)).fetchone()
            if row is not None:
                return row["orphan_id"], False
            orphan_id = "orp_" + key_sha[:16]
            c.execute("INSERT INTO orphans (orphan_id, source, request_sha, amends, task_ref, request_preview, "
                      "request_sha256, criteria, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (orphan_id, source, key_sha, redact(amends)[:120], task_ref, preview, sha,
                       json.dumps(criteria, ensure_ascii=False), now))
        return orphan_id, True

    def orphans(self, state: str = "open") -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT * FROM orphans WHERE state = ? ORDER BY created_at", (state,)).fetchall()
        return [{**dict(r), "criteria": json.loads(r["criteria"])} for r in rows]

    def record_retirement(self, repo: str, feature_id: str, approval_ref: str, by: str, now: float) -> None:
        if not FEATURE_ID.fullmatch(feature_id or "") or not approval_refs([approval_ref]) or not by:
            raise ValueError("retirement needs a feature id, an approval reference and who decided it")
        with self._tx() as c:
            c.execute("INSERT INTO retirements (repo, feature_id, approval_ref, by, recorded_at) VALUES "
                      "(?, ?, ?, ?, ?) ON CONFLICT(repo, feature_id) DO UPDATE SET approval_ref = "
                      "excluded.approval_ref, by = excluded.by, recorded_at = excluded.recorded_at",
                      (repo, feature_id, approval_ref, redact(by)[:80], now))

    def retirements(self, repo: str) -> dict[str, str]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT feature_id, approval_ref, by FROM retirements WHERE repo = ?",
                             (repo,)).fetchall()
        return {r["feature_id"]: f"{r['approval_ref']} (by {r['by']})" for r in rows}

    def accept_release(self, repo: str, ref: str, by: str, now: float) -> None:
        """Stores an immutable commit SHA: a branch name would move and make
        later candidates compare against themselves."""
        if not re.fullmatch(r"[0-9a-f]{40}", ref or ""):
            raise ValueError("accept_release needs a resolved 40-hex commit sha")
        with self._tx() as c:
            # The latest acceptance is always current: strictly after every
            # earlier one, even within the same clock tick.
            latest = c.execute("SELECT MAX(accepted_at) AS t FROM releases WHERE repo = ?", (repo,)).fetchone()
            if latest is not None and latest["t"] is not None and now <= float(latest["t"]):
                now = float(latest["t"]) + 1e-3
            c.execute("INSERT INTO releases (repo, ref, accepted_at, accepted_by) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT(repo, ref) DO UPDATE SET accepted_at = excluded.accepted_at, "
                      "accepted_by = excluded.accepted_by", (repo, ref, now, by))

    def last_release(self, repo: str) -> str | None:
        with self._tx(write=False) as c:
            row = c.execute("SELECT ref FROM releases WHERE repo = ? ORDER BY accepted_at DESC LIMIT 1",
                            (repo,)).fetchone()
        return row["ref"] if row else None

    def requests_of(self, intent_id: str) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT * FROM intent_requests WHERE intent_id = ? ORDER BY received_at",
                             (intent_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- findings --------------------------------------------------------------
    def upsert_finding(self, key: str, kind: str, *, intent_id: str | None, task_ref: str | None,
                       feature_id: str | None, repo: str | None, detail: dict[str, Any],
                       now: float) -> bool:
        """One row per finding_key forever; returns True only when new."""
        action = "ask_owner" if kind in OWNER_KINDS else ("ask_muse" if kind in ASK_KINDS else "none")
        body = _finding_body(detail)
        with self._tx() as c:
            row = c.execute("SELECT state FROM findings WHERE finding_key = ?", (key,)).fetchone()
            if row is not None:
                if row["state"] == "resolved":
                    # Detected again after it was resolved: a recurring
                    # regression is open again (and routed again).
                    c.execute("UPDATE findings SET updated_at = ?, detail = ?, state = 'proposed', "
                              "dispatched_ref = NULL WHERE finding_key = ?", (now, body, key))
                    return True
                c.execute("UPDATE findings SET updated_at = ?, detail = ? WHERE finding_key = ?", (now, body, key))
                return False
            c.execute("INSERT INTO findings (finding_key, created_at, updated_at, kind, severity, action, "
                      "intent_id, task_ref, feature_id, repo, detail, state) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed')",
                      (key, now, now, kind, SEVERITY.get(kind, "info"), action, intent_id, task_ref,
                       feature_id, repo, body))
        return True

    def resolve_finding(self, key: str, now: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE findings SET state = 'resolved', updated_at = ? WHERE finding_key = ? "
                      "AND state != 'resolved'", (now, key))

    def mark_dispatched(self, key: str, ref: str, now: float) -> bool:
        with self._tx() as c:
            cur = c.execute("UPDATE findings SET state = 'dispatched', dispatched_ref = ?, updated_at = ? "
                            "WHERE finding_key = ? AND state = 'proposed'", (ref, now, key))
        return cur.rowcount == 1

    def findings(self, *, state: str | None = None, limit: int = 500, intent_id: str | None = None,
                 open_only: bool = False, action: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if state:
            clauses.append("state = ?")
            params.append(state)
        if intent_id:
            clauses.append("intent_id = ?")
            params.append(intent_id)
        if open_only:
            clauses.append("state != 'resolved'")
        query = "SELECT * FROM findings" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        query += " ORDER BY created_at LIMIT ?"
        params.append(limit)
        with self._tx(write=False) as c:
            rows = c.execute(query, params).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    # -- cursors, runs, lease -------------------------------------------------
    def mark_seen(self, source: str, ref: str, row_updated_at: float) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO seen (source, ref, row_updated_at) VALUES (?, ?, ?) ON CONFLICT(source, ref) "
                      "DO UPDATE SET row_updated_at = MAX(row_updated_at, excluded.row_updated_at)",
                      (source, ref, row_updated_at))

    def unseen(self, source: str, rows: list[tuple[str, float]]) -> set[str]:
        """Refs among `rows` (ref, updated_at) not yet traced at that version."""
        out: set[str] = set()
        with self._tx(write=False) as c:
            for ref, updated in rows:
                row = c.execute("SELECT row_updated_at FROM seen WHERE source = ? AND ref = ?",
                                (source, ref)).fetchone()
                if row is None or float(row["row_updated_at"]) < updated:
                    out.add(ref)
        return out

    def cursor(self, name: str) -> dict[str, Any]:
        with self._tx(write=False) as c:
            row = c.execute("SELECT position FROM cursors WHERE name = ?", (name,)).fetchone()
        return json.loads(row["position"]) if row else {}

    def set_cursor(self, name: str, position: dict[str, Any], *, lease: tuple[str, str] | None = None,
                   now: float | None = None) -> bool:
        """With `lease=(name, holder)` the write happens only while that
        holder still owns the lease (a stale run never overwrites progress)."""
        with self._tx() as c:
            if lease is not None:
                row = c.execute("SELECT holder, expires_at FROM lease WHERE name = ?", (lease[0],)).fetchone()
                if row is None or row["holder"] != lease[1] or row["expires_at"] <= (now if now is not None
                                                                                       else time.time()):
                    return False
            c.execute("INSERT INTO cursors (name, position, updated_at) VALUES (?, ?, ?) "
                      "ON CONFLICT(name) DO UPDATE SET position = excluded.position, "
                      "updated_at = excluded.updated_at", (name, json.dumps(position), time.time()))
        return True

    def renew_lease(self, name: str, holder: str, ttl: float, now: float) -> bool:
        with self._tx() as c:
            cur = c.execute("UPDATE lease SET expires_at = ? WHERE name = ? AND holder = ? AND expires_at > ?",
                            (now + ttl, name, holder, now))
        return cur.rowcount == 1

    def acquire_lease(self, name: str, holder: str, ttl: float, now: float) -> bool:
        with self._tx() as c:
            row = c.execute("SELECT holder, expires_at FROM lease WHERE name = ?", (name,)).fetchone()
            if row is not None and row["expires_at"] > now:
                return False            # held -- by anyone, including this holder (no re-entry)
            c.execute("INSERT INTO lease (name, holder, expires_at) VALUES (?, ?, ?) ON CONFLICT(name) "
                      "DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at",
                      (name, holder, now + ttl))
        return True

    def release_lease(self, name: str, holder: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM lease WHERE name = ? AND holder = ?", (name, holder))

    def record_run(self, run: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO runs (run_id, kind, started_at, finished_at, status, scanned, "
                      "findings_new, error) VALUES (:run_id, :kind, :started_at, :finished_at, :status, "
                      ":scanned, :findings_new, :error)", run)
            c.execute("DELETE FROM runs WHERE run_id NOT IN (SELECT run_id FROM runs "
                      "ORDER BY started_at DESC LIMIT 500)")

    def last_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            rows = c.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> dict[str, Any]:
        with self._tx() as c:
            intents = dict(c.execute("SELECT state, COUNT(*) FROM intents GROUP BY state").fetchall())
            findings = {f"{k}:{s}": n for k, s, n in
                        c.execute("SELECT kind, state, COUNT(*) FROM findings GROUP BY kind, state")}
        return {"intents": intents, "findings": findings}


# ---------------------------------------------------------------------------
# Steward
# ---------------------------------------------------------------------------

@dataclass
class StewardConfig:
    enabled: bool = False
    #: dry_run: record + report only. propose: also submit one Muse task per
    #: real gap (idempotent per finding). Never edits a spec or a task state.
    mode: str = "dry_run"
    interval_seconds: int = 900
    batch_limit: int = 200
    budget_seconds: float = 20.0
    daily_audit_hour: int = 3
    daily_batch_limit: int = 1000
    max_eval_attempts: int = 6
    #: Tasks created before this epoch are counted, never judged.
    trace_since: float = 0.0
    #: repo ("owner/name") -> local checkout holding its manifest + spec.
    repos: dict[str, str] = field(default_factory=dict)
    #: target session prefix -> repo, for intakes that do not name one.
    target_repos: dict[str, str] = field(default_factory=dict)


Resolver = Callable[[str, int], "dict[str, Any] | None"]


class SpecSteward:
    """Intake (event-driven, inside the ingress call) + reconciliation."""

    def __init__(self, store: StewardStore, config: StewardConfig, *,
                 direct_db: str | Path | None = None, muse_db: str | Path | None = None,
                 pr_resolver: Resolver | None = None,
                 ci_resolver: Callable[[str, str], str] | None = None,
                 muse_submit: Callable[..., Any] | None = None,
                 spec_loader: Callable[[Path], RepoSpec] = load_repo_spec,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.config = config
        self.direct_db = Path(direct_db) if direct_db else None
        self.muse_db = Path(muse_db) if muse_db else None
        self.pr_resolver = pr_resolver
        self.ci_resolver = ci_resolver
        self.muse_submit = muse_submit
        self._spec_loader = spec_loader
        self._specs: dict[str, tuple[float, RepoSpec | None, str | None]] = {}
        self.clock = clock
        self.holder = uuid.uuid4().hex
        import queue as _queue
        self._settle_queue: Any = _queue.Queue(maxsize=256)
        self._worker_lock = threading.Lock()
        self._worker: threading.Thread | None = None

    # -- spec access (cached per cycle, bounded) ------------------------------
    def spec(self, repo: str) -> RepoSpec | None:
        root = self.config.repos.get(repo)
        if not root:
            return None
        cached = self._specs.get(repo)
        if cached and self.clock() - cached[0] < 60:
            return cached[1]
        try:
            spec, error = self._spec_loader(Path(root)), None
        except (OSError, ValueError) as exc:
            spec, error = None, f"{type(exc).__name__}: {exc}"[:300]
        self._specs[repo] = (self.clock(), spec, error)
        return spec

    def _repo_for(self, target: str, declared: Any) -> str:
        if isinstance(declared, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", declared):
            return declared
        name = target.split("/", 1)[-1] if target else ""
        for prefix, repo in sorted(self.config.target_repos.items(), key=lambda kv: -len(kv[0])):
            if name.startswith(prefix):
                return repo
        return UNKNOWN

    # -- 1. intake --------------------------------------------------------------
    def on_intake(self, *, source: str, request_key: str | None, task_ref: str | None, target: str,
                  text: str | None, title: str | None = None, metadata: dict | None = None,
                  started_at: float | None = None) -> dict[str, Any]:
        """Record one delegated request; match it against active work.

        Never raises into the caller and never refuses: the result is an
        advisory the ingress attaches to its own answer."""
        try:
            return self._intake(source=source, request_key=request_key, task_ref=task_ref, target=target,
                                text=text, title=title, metadata=metadata or {}, started_at=started_at)
        except Exception as exc:  # noqa: BLE001 -- advisory path must not break delegation
            _log.exception("SpecGuard intake failed")
            return {"recorded": False, "error": type(exc).__name__}

    def _intake(self, *, source, request_key, task_ref, target, text, title, metadata, started_at):
        now = self.clock()
        context = metadata.get("context")
        context = _safe_json(context) if isinstance(context, str) else (context if isinstance(context, dict) else {})
        trace = metadata.get("trace") if isinstance(metadata.get("trace"), dict) else (
            context.get("trace") if isinstance(context.get("trace"), dict) else metadata)
        # Acceptance given beside the trace (Muse's own column, or inside a
        # JSON context string) counts too.
        context_trace = context.get("trace") if isinstance(context.get("trace"), dict) else {}
        acceptance = _merge_acceptance(trace.get("acceptance"),
                                       metadata.get("acceptance") if trace is not metadata else None,
                                       context.get("acceptance"),
                                       context_trace.get("acceptance") if context_trace is not trace else None)
        full = "\n".join(part for part in (title, text) if part)
        key = _safe_key(request_key or (f"task:{task_ref}" if task_ref else
                                        "sha:" + hashlib.sha256(full.encode()).hexdigest()[:32]))
        if trace.get("amends"):
            return self.on_amendment(source=source, request_key=key, amends=str(trace["amends"]),
                                     text=full, task_ref=task_ref, acceptance=acceptance)
        repo = self._repo_for(target, trace.get("repo"))
        declared = trace.get("feature") or trace.get("features") or []
        declared = [declared] if isinstance(declared, str) else (list(declared) if isinstance(declared, (list, tuple))
                                                                  else [])
        feature_ids = [f for f in declared if isinstance(f, str) and FEATURE_ID.fullmatch(f)]
        retire = str(trace.get("change_kind") or "").lower() == "retire"
        if not retire:
            # A retirement covers ONLY the features it declares: an ID merely
            # mentioned in its prose ("keep ABC-F002") is never retired.
            # From the REDACTED text: a credential value never becomes a feature id.
            feature_ids = list(dict.fromkeys(feature_ids + extract_feature_ids(redact(title), redact(text))))
        feature_ids = feature_ids[:20]
        # Redact BEFORE clipping: a clip must never cut a secret off from its key.
        behavior = redact(str(trace.get("intended_behavior") or title or text or ""))[:MAX_BEHAVIOR]
        safe_text = redact(text or "")[:2000]
        impact = normalize_impact(trace.get("impact"))
        exempt = str(trace.get("docs_exempt") or "").lower()
        change_kind = exempt if exempt in {"refactor", "chore", "read_only"} else \
            str(trace.get("change_kind") or ("unknown" if not feature_ids else "behavior")).lower()
        if change_kind not in CHANGE_KINDS:
            change_kind = UNKNOWN
        approvals = approval_refs(trace.get("approvals"))
        record = {
            "intent_id": "int_" + uuid.uuid4().hex[:16], "created_at": now, "updated_at": now,
            "source": _safe_label(source), "request_key": str(key)[:200],
            "task_ref": task_ref, "parent_ref": redact(str(trace.get("parent") or UNKNOWN))[:120],
            "owner": redact(str(trace.get("owner") or target or UNKNOWN))[:160],
            "target": redact(target or UNKNOWN)[:160],
            "repo": repo, "feature_ids": feature_ids, "intended_behavior": behavior,
            "impact": impact, "tokens": intent_tokens(behavior + " " + safe_text),
            "change_kind": change_kind[:40], "approvals": approvals,
            "change_labels": classify_intake(f"{title or ''}\n{text or ''}\n{behavior}", trace),
            "request_sha256": hashlib.sha256(full.encode()).hexdigest(),
            "request_preview": redact(full)[:MAX_PREVIEW], "state": "open",
            "started_at": started_at or now,
        }
        criteria = extract_criteria(full, acceptance)
        parent = self._parent_intent(record["parent_ref"])
        if parent is not None:
            # Muse / agent handoff: the child carries every active criterion of
            # its parent, so a split never drops one silently.
            criteria += [c["text"] for c in self.store.criteria_of(parent["intent_id"])]
        stored, created = self.store.insert_intent(record, criteria)
        advisory: dict[str, Any] = {"recorded": True, "intent_id": stored["intent_id"],
                                    "replayed": not created, "repo": stored["repo"],
                                    "feature_ids": stored["feature_ids"],
                                    "change_labels": stored["change_labels"],
                                    "unknown": sorted(k for k, v in stored["impact"].items() if v == UNKNOWN)}
        advisory["criteria"] = [c["criterion_id"] for c in self.store.criteria_of(stored["intent_id"])]
        if not created and stored.get("matched_at") is not None:
            return advisory
        return self._match(stored, full=full, acceptance=acceptance, task_ref=task_ref, now=now,
                           advisory=advisory)

    def _match(self, stored: dict[str, Any], *, full: str, acceptance: Any, task_ref: str | None, now: float,
               advisory: dict[str, Any]) -> dict[str, Any]:
        repo = stored["repo"]
        # First intake, or a replay of one whose matching never finished
        # (crash between steps): matching and the duplicate merge re-run;
        # every step is idempotent.
        duplicate_of, overlaps = None, []
        if stored.get("duplicate_of"):
            duplicate_of = self._resolve(stored["duplicate_of"])
        else:
            for other in self.store.open_intents(repo, limit=200):
                if other["intent_id"] == stored["intent_id"]:
                    continue
                verdict = classify_pair(stored, other)
                if verdict == "DUPLICATE" and duplicate_of is None:
                    duplicate_of = other
                elif verdict and len(overlaps) < 10:
                    overlaps.append(other["intent_id"])
        if duplicate_of is not None:
            root = duplicate_of["duplicate_of"] or duplicate_of["intent_id"]
            self.store.update_intent(stored["intent_id"], duplicate_of=root, state="duplicate")
            # Dedupe keeps every distinct criterion: the duplicate's request is
            # an amendment of the root (its own receipt, a new version).
            # The child's STORED criteria go along (inherited parent criteria
            # included), not only its own text: nothing is lost in the merge.
            carried = _merge_acceptance(acceptance, [c["text"] for c in self.store.criteria_of(stored["intent_id"])])
            merged = self.on_amendment(source=f"{stored['source']}#dup", request_key=stored["request_key"],
                                       amends=root, text=full, task_ref=task_ref,
                                       acceptance=carried, kind="duplicate")
            advisory.update(duplicate_of=root, attach_to=duplicate_of.get("task_ref"),
                            root_version=merged.get("version"), criteria_added_to_root=merged.get("criteria"),
                            advice="same intent as an active task: attach to it; do not start a second writer")
            if task_ref and duplicate_of.get("task_ref") and task_ref != duplicate_of["task_ref"] \
                    and stored["owner"] != duplicate_of["owner"]:
                self.store.upsert_finding(
                    f"DUPLICATE_WRITER:{root}:{stored['intent_id']}", "DUPLICATE_WRITER",
                    intent_id=stored["intent_id"], task_ref=task_ref,
                    feature_id=(stored["feature_ids"] or [None])[0], repo=repo,
                    detail={"duplicate_of": root, "existing_task": duplicate_of.get("task_ref"),
                            "existing_owner": duplicate_of["owner"], "new_owner": stored["owner"],
                            "sources": [duplicate_of["source"], stored["source"]]}, now=now)
        if overlaps:
            self.store.update_intent(stored["intent_id"], overlaps=overlaps)
            advisory.update(overlaps=overlaps, advice=advisory.get("advice") or
                            "overlapping scope with active work: coordinate through the parent; "
                            "one writer per file set")
            for other_id in overlaps:
                self.store.upsert_finding(
                    f"OVERLAP:{min(other_id, stored['intent_id'])}:{max(other_id, stored['intent_id'])}",
                    "OVERLAP", intent_id=stored["intent_id"], task_ref=task_ref,
                    feature_id=(stored["feature_ids"] or [None])[0], repo=repo,
                    detail={"with": other_id}, now=now)
        spec = self.spec(repo)
        if spec is not None:
            unknown = [fid for fid in stored["feature_ids"] if fid not in spec.features]
            if unknown:      # one finding per intake, one write
                self.store.upsert_finding(f"UNKNOWN_FEATURE:{stored['intent_id']}", "UNKNOWN_FEATURE",
                                          intent_id=stored["intent_id"], task_ref=task_ref, feature_id=unknown[0],
                                          repo=repo, detail={"features": unknown, "proposal": "add a feature "
                                                             "row, status REQUESTED, before verified closure"},
                                          now=now)
        if stored["change_kind"] == "retire":
            # Never honoured automatically: the release owner records a
            # retirement explicitly (terminal-mcp-specguard retire).
            self.store.upsert_finding(f"RETIREMENT_REQUESTED:{stored['intent_id']}", "RETIREMENT_REQUESTED",
                                      intent_id=stored["intent_id"], task_ref=task_ref,
                                      feature_id=(stored["feature_ids"] or [None])[0], repo=repo,
                                      detail={"features": stored["feature_ids"], "approvals": stored["approvals"],
                                              "why": "removal of a feature is an owner decision; until recorded "
                                                     "by the release owner the feature stays protected"}, now=now)
        self.store.update_intent(stored["intent_id"], matched_at=now)
        return advisory

    def _rematch(self, intent: dict[str, Any]) -> None:
        """Finish matching for an intent whose intake was interrupted (crash
        between steps); its own stored criteria are merged into a root."""
        texts = [c["text"] for c in self.store.criteria_of(intent["intent_id"])]
        self._match(intent, full=intent["request_preview"], acceptance=texts or None, task_ref=intent["task_ref"],
                    now=self.clock(), advisory={})


    def _parent_intent(self, parent_ref: str | None) -> dict[str, Any] | None:
        if not parent_ref or parent_ref == UNKNOWN:
            return None
        ref = parent_ref.split(":", 1)[1] if parent_ref.startswith(("muse:", "task:")) else parent_ref
        return self._resolve(ref)

    def _resolve(self, ref: str) -> dict[str, Any] | None:
        """An intent by intent id or task ref; a duplicate resolves to its root."""
        with self.store._tx() as c:  # noqa: SLF001
            row = c.execute("SELECT * FROM intents WHERE intent_id = ?", (ref,)).fetchone()
        intent = self.store._intent(row) if row is not None else self.store.intent_by_task(ref)  # noqa: SLF001
        if intent is not None and intent.get("duplicate_of"):
            with self.store._tx() as c:  # noqa: SLF001
                root = c.execute("SELECT * FROM intents WHERE intent_id = ?", (intent["duplicate_of"],)).fetchone()
            intent = self.store._intent(root) or intent  # noqa: SLF001
        return intent

    def on_amendment(self, *, source: str, request_key: str, amends: str, text: str | None,
                     task_ref: str | None = None, acceptance: Any = None,
                     kind: str = "amendment") -> dict[str, Any]:
        request_key = _safe_key(request_key)
        source = _safe_label(source)
        """A follow-up message, Muse handoff note or duplicate request: a new
        version of an existing intent with its own redacted receipt. A
        follow-up whose intent cannot be found is never dropped: it becomes
        an ORPHAN_REQUEST routed for attachment."""
        now = self.clock()
        preview, sha = redact(text or "")[:MAX_PREVIEW], hashlib.sha256((text or "").encode()).hexdigest()
        intent = self._resolve(amends)
        criteria = extract_criteria(text, acceptance)
        if intent is None:
            orphan_id, _ = self.store.add_orphan(source=source, request_key=request_key, amends=amends,
                                                 task_ref=task_ref, preview=preview, sha=sha, criteria=criteria,
                                                 now=now)
            self.store.upsert_finding(
                f"ORPHAN_REQUEST:{orphan_id}", "ORPHAN_REQUEST", intent_id=None, task_ref=task_ref,
                feature_id=None, repo=None, detail={"orphan_id": orphan_id, "amends": amends[:120],
                                                    "request_preview": preview, "request_sha256": sha,
                                                    "source": source, "criteria_count": len(criteria),
                                                    "why": "follow-up for an intent that is not recorded; "
                                                           "kept here until it is attached"}, now=now)
            return {"recorded": False, "orphan": True, "orphan_id": orphan_id, "amends": amends[:120]}
        # Receipt, version and criteria commit together; new criteria re-open
        # evaluation in the same transaction.
        receipt, version, added = self.store.add_receipt(
            intent["intent_id"], source=source, request_key=request_key, task_ref=task_ref, preview=preview,
            sha=sha, kind=kind, now=now, criteria=criteria)
        if receipt is None:
            return {"recorded": True, "replayed": True, "intent_id": intent["intent_id"], "version": version}
        return {"recorded": True, "intent_id": intent["intent_id"], "version": version, "receipt": receipt,
                "criteria": added, "kind": kind}

    def link_task(self, intent_id: str, task_ref: str) -> None:
        self.store.update_intent(intent_id, task_ref=task_ref)

    # -- 2. completion (event-driven hook + reconciliation) ----------------------
    def settle_async(self, task_ref: str, *, outcome: str, completed_at: float | None,
                     reason: str | None = None) -> bool:
        """Event hook for the supervisor tick: O(1), never blocks. Evidence
        is fetched on one background worker; a full queue (or a crash) is
        covered by the timer scan, which re-reads the durable task row."""
        try:
            self._settle_queue.put_nowait((task_ref, outcome, completed_at, reason))
        except Exception:  # noqa: BLE001 -- queue.Full: the timer reconciles it
            return False
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._settle_worker, name="specguard-settle", daemon=True)
                self._worker.start()
        return True

    def _settle_worker(self) -> None:
        import queue as _queue
        while True:
            try:
                task_ref, outcome, completed_at, reason = self._settle_queue.get(timeout=30)
            except _queue.Empty:
                return
            self.on_task_settled(task_ref, outcome=outcome, completed_at=completed_at, reason=reason)

    def on_task_settled(self, task_ref: str, *, outcome: str, completed_at: float | None,
                        reason: str | None = None) -> dict[str, Any] | None:
        """Record one task's settlement (the original task or one that amended
        the intent) and evaluate. None when nothing is traced; {'failed': True}
        when it could not be recorded (the scanner must not advance)."""
        try:
            intent = self.store.intent_by_task(task_ref)
            if intent is None:
                return None
            done_at = float(completed_at or self.clock())
            changed = self.store.record_settlement(intent["intent_id"], task_ref, str(outcome).upper(), done_at,
                                                   redact(reason or "")[:MAX_SETTLEMENT_REASON], self.clock())
            if task_ref == intent["task_ref"] and (intent["completed_at"] is None
                                                   or intent["outcome"] != str(outcome).upper()):
                self.store.update_intent(intent["intent_id"], completed_at=done_at, outcome=str(outcome).upper())
            elif not changed and intent["evaluated_at"] is not None:
                return {"evaluated": False, "unchanged": True}
            result = self.evaluate(intent["intent_id"])
            if intent.get("duplicate_of"):
                root = self.evaluate(intent["duplicate_of"])     # the root's coverage includes this evidence
                result = {**result, "root": root,
                          "new_findings": [*(result.get("new_findings") or []), *(root.get("new_findings") or [])]}
            return result
        except Exception:  # noqa: BLE001 -- never breaks the caller
            _log.exception("SpecGuard completion hook failed")
            return {"failed": True}

    def evaluate(self, intent_id: str) -> dict[str, Any]:
        """Compare declared intent with actual evidence; record findings.
        Re-runnable: every finding is keyed, so a repeat adds nothing."""
        now = self.clock()
        with self.store._tx() as c:  # noqa: SLF001 -- same module
            intent = self.store._intent(c.execute("SELECT * FROM intents WHERE intent_id = ?",
                                                  (intent_id,)).fetchone())
        if intent is None or intent["completed_at"] is None:
            return {"evaluated": False}
        new: list[str] = []
        def finding(kind: str, detail: dict[str, Any], feature: str | None = None, suffix: str = "") -> None:
            key = f"{kind}:{intent['intent_id']}{':' + suffix if suffix else ''}"
            if self.store.upsert_finding(key, kind, intent_id=intent["intent_id"], task_ref=intent["task_ref"],
                                         feature_id=feature or (intent["feature_ids"] or [None])[0],
                                         repo=intent["repo"], detail=detail, now=now):
                new.append(key)
        outcome = (intent["outcome"] or "").upper()
        exempt = intent["change_kind"] in {"refactor", "chore", "read_only"}
        settled = self.store.settlements_of(intent_id)
        reason = "\n".join(x["reason"] for x in settled)
        read_rev = intent["rev"]
        all_refs = extract_pr_refs(reason + " " + json.dumps(intent["evidence"].get("prs", [])), intent["repo"])
        refs = all_refs[:MAX_PR_REFS]
        prs: list[dict[str, Any]] = []
        unavailable = False
        for repo, number in refs:
            info = None
            if self.pr_resolver is not None:
                try:
                    info = self.pr_resolver(repo, number)
                except Exception:  # noqa: BLE001 -- offline is "unknown", never a verdict
                    info = None
            if info is None:
                unavailable = True
                continue
            prs.append({"repo": repo, "number": number, **{k: info.get(k) for k in
                        ("state", "merged", "head_sha", "merge_sha", "files", "body")}})
        if unavailable and intent["eval_attempts"] + 1 < self.config.max_eval_attempts:
            self.store.update_intent(intent["intent_id"], eval_attempts=intent["eval_attempts"] + 1)
            return {"evaluated": False, "retry": True}
        changed = sorted({f for pr in prs for f in (pr.get("files") or [])})
        corpus = reason + "\n" + "\n".join(str(pr.get("body") or "") for pr in prs)
        evidence = {**intent["evidence"], "prs": [{k: v for k, v in pr.items() if k not in ("files", "body")}
                                                  for pr in prs],
                    "changed_paths": changed[:300], "evidence_unavailable": unavailable}
        spec = self.spec(intent["repo"]) if intent["repo"] != UNKNOWN else None
        if outcome == "DONE":
            if not exempt and intent["change_kind"] != "read_only" and not refs:
                if intent["feature_ids"] or intent["change_kind"] == "behavior":
                    finding("EVIDENCE_MISSING", {"why": "DONE without a PR/commit reference for a "
                                                        "behavior change; nothing is promoted"})
            for pr in prs:
                if pr.get("state") == "closed" and not pr.get("merged"):
                    finding("FALSE_DONE_RISK", {"pr": _pr_ref(pr), "why": "task DONE but its PR was closed "
                                                                 "without merging"}, suffix=str(pr["number"]))
                elif not pr.get("merged"):
                    finding("PR_NOT_MERGED", {"pr": _pr_ref(pr)}, suffix=str(pr["number"]))
                ci = None
                if self.ci_resolver is not None and (pr.get("merge_sha") or pr.get("head_sha")):
                    try:
                        ci = self.ci_resolver(pr["repo"], pr.get("merge_sha") or pr.get("head_sha"))
                    except Exception:  # noqa: BLE001
                        ci = None
                pr["ci"] = ci or UNKNOWN
                if ci == "FAILED":
                    finding("CI_FAILED", {"pr": _pr_ref(pr)}, suffix=str(pr["number"]))
            if changed:
                actual = classify_diff(changed, actual_impact(changed, spec.module_paths if spec else {},
                                                              spec.manifest if spec else {}))
                evidence["actual_change_labels"] = actual
                declared = set(intent["change_labels"])
                undeclared = sorted((set(actual) & {"data", "security", "release", "upgrade"}) - declared)
                claimed_safe = declared and declared <= {"refactor", "chore", "docs", "read_only"}
                if undeclared or (claimed_safe and "behavior" in actual):
                    finding("CHANGE_CLASS_MISMATCH", {"declared": sorted(declared), "actual": actual,
                                                      "undeclared": undeclared,
                                                      "why": "the diff does more than the approved change class"
                                                      if undeclared else "declared non-behavioral, diff changes "
                                                      "behavior"})
            if changed and behavior_changing(changed) and not exempt:
                spec_paths = {spec.spec_path} if spec else set()
                spec_paths |= set((spec.manifest.get("also_update") or []) if spec else [])
                if spec is None or not (spec_paths & set(changed)):
                    finding("MISSED_SPEC_UPDATE", {"changed_paths": changed[:50],
                                                   "expected_any_of": sorted(spec_paths) or ["<repo spec>"]})
                if not intent["feature_ids"]:
                    finding("MISSING_FEATURE_LINK", {"changed_paths": changed[:50]})
            if changed and spec is not None:
                actual = actual_impact(changed, spec.module_paths, spec.manifest)
                evidence["actual_impact"] = actual
                declared = intent["impact"]
                if declared.get("module") == UNKNOWN:
                    finding("IMPACT_UNDECLARED", {"actual": actual})
                else:
                    extra = sorted(set(actual["module"]) - set(declared["module"]))
                    if extra:
                        finding("SCOPE_DRIFT", {"declared_modules": declared["module"],
                                                "actual_modules": actual["module"], "outside_scope": extra})
            uncovered = self._criteria_coverage(intent, corpus, prs, exempt, now, new)
            # Absence only resolves on complete evidence: every PR read (none
            # past the reference cap), no body or reason clipped.
            complete = (not unavailable and len(all_refs) <= MAX_PR_REFS
                        and all(len(x["reason"]) < MAX_SETTLEMENT_REASON for x in settled)
                        and all(pr.get("body") is not None and len(pr["body"]) < MAX_PR_BODY for pr in prs))
            self._added_behavior(intent, [x["reason"] for x in settled] + [pr.get("body") for pr in prs],
                                 prs, now, new, complete=complete)
            if spec is not None:
                merged = [pr for pr in prs if pr.get("merged")]
                green = merged and all(pr.get("ci") in ("DONE", UNKNOWN) for pr in merged) and not uncovered
                for fid in intent["feature_ids"]:
                    feature = spec.features.get(fid)
                    if feature is None:
                        continue
                    rank = _LIFECYCLE_RANK.get(feature.lifecycle or "", -1)
                    if rank >= _LIFECYCLE_RANK["implemented"] and not merged and prs:
                        finding("STATUS_AHEAD_OF_EVIDENCE", {"feature": fid, "spec_status": feature.status_text,
                                                             "evidence": "linked PR not merged"}, feature=fid,
                                suffix=fid)
                    if green and rank < _LIFECYCLE_RANK["implemented"] and not self.withheld(fid):
                        finding("PROPOSED_STATUS", {"feature": fid, "from": feature.status_text,
                                                    "to": "IMPLEMENTED_NOT_LIVE_VERIFIED",
                                                    "why": "merged with green/unknown CI; live and deploy "
                                                           "evidence are never inferred"}, feature=fid,
                                suffix=fid)
                    if (intent["change_kind"] == "behavior_change_of_approved"
                            and rank >= _LIFECYCLE_RANK["approved"] and not intent["approvals"]):
                        finding("CONFLICTING_SPEC", {"feature": fid, "spec_status": feature.status_text,
                                                     "why": "changes approved behavior without an approval ref; "
                                                            "owner decision"}, feature=fid, suffix=fid)
        if not self.store.finish_evaluation(intent["intent_id"], read_rev,
                                            evidence=redact_obj(evidence), evaluated_at=now,
                                            eval_attempts=intent["eval_attempts"] + 1, updated_at=time.time(),
                                            state="closed" if intent["state"] == "open" else intent["state"]):
            # An amendment landed while this ran: stay pending, re-run next sweep.
            return {"evaluated": False, "superseded": True, "new_findings": new}
        return {"evaluated": True, "new_findings": new}

    def _criteria_coverage(self, intent: dict[str, Any], corpus: str, prs: list[dict[str, Any]],
                           exempt: bool, now: float, new: list[str]) -> list[dict[str, Any]]:
        """Every active criterion of a behavior change must be cited by ID
        (`<intent>.acN`) or short hash (`ac:<8 hex>`) in the completion
        report or the PR body. Uncovered => routed to the owner with the
        receipt; a later citation resolves it (recovery)."""
        if exempt or not (intent["feature_ids"] or intent["change_kind"].startswith("behavior")):
            return []
        uncovered = []
        for crit in self.store.criteria_of(intent["intent_id"]):
            key = f"CRITERION_UNCOVERED:{intent['intent_id']}:{crit['criterion_id']}"
            # Exact citation: `int_x.ac1` must not be satisfied by `int_x.ac10`.
            if re.search(re.escape(crit["criterion_id"]) + r"(?![0-9])", corpus) or \
                    re.search(r"\bac:" + crit["sha"][:8] + r"(?![0-9a-f])", corpus):
                self.store.resolve_finding(key, now)
                continue
            uncovered.append(crit)
            if self.store.upsert_finding(
                    key, "CRITERION_UNCOVERED", intent_id=intent["intent_id"], task_ref=intent["task_ref"],
                    feature_id=(intent["feature_ids"] or [None])[0], repo=intent["repo"],
                    detail={"criterion": crit["criterion_id"], "text": crit["text"], "version": crit["version"],
                            "receipt": crit["receipt_id"], "route_to": intent["owner"],
                            "evidence": {"task": intent["task_ref"],
                                         "prs": [f"{p['repo']}#{p['number']}" for p in prs]},
                            "why": "an approved instruction has no cited test/QA evidence; the feature's "
                                   "verified status is withheld until it is proven or explicitly retired"},
                    now=now):
                new.append(key)
        return uncovered

    def _added_behavior(self, intent: dict[str, Any], sources: list[str | None], prs: list[dict[str, Any]],
                        now: float, new: list[str], *, complete: bool = True) -> None:
        """Owner Requirement First: user-visible behavior the executor
        reported adding beyond the request is advisory unless it cites an
        active criterion of this intent (an amendment counts) or one of the
        intent's recorded approval refs. Never inferred, never a block: it
        does not withhold the feature. A finding clears only when the same
        behavior is re-reported with a valid citation on complete evidence
        (or by review); a report that disappears never clears it."""
        crits = self.store.criteria_of(intent["intent_id"])
        items: list[str] = []
        truncated = False
        for source in sources:                   # each report/PR body parsed on its own
            found, cut = added_behavior_items(source)
            items += found
            truncated |= cut
        items = list(dict.fromkeys(items))
        truncated |= len(items) > MAX_ADDED_ITEMS
        patterns = [re.compile(r"(?<![\w.])" + re.escape(c["criterion_id"]) + r"(?![\w-]|\.[\w])")
                    for c in crits]
        patterns += [re.compile(r"(?<![\w.])ac:" + c["sha"][:8] + r"(?![\w-])") for c in crits]
        patterns += [re.compile(r"(?<![\w.:/#-])" + re.escape(ref) + r"(?![\w:/-]|\.[\w.:/-])")
                     for ref in intent["approvals"] if ref]
        # One decision per normalized key: open if ANY report of it is
        # uncovered, whatever order the sources came in.
        by_key: dict[str, tuple[str, bool]] = {}
        citation = re.compile("|".join(p.pattern for p in patterns)) if patterns else None
        for item in items[:MAX_ADDED_ITEMS]:
            key = f"UNAPPROVED_ADDED_BEHAVIOR:{intent['intent_id']}:{_added_key(item, citation)}"
            # A citation counts unless a negation sits just before it
            # ("not authorized by owner:x"); a negation elsewhere in the item
            # ("PIN login without phone confirmation") does not cancel it.
            covered = any(not _NEGATED.search(re.split(r"[(,;]", item[max(0, m.start() - 40):m.start()])[-1])
                          for pattern in patterns for m in pattern.finditer(item))
            seen = by_key.get(key)
            if seen is None or (seen[1] and not covered):
                by_key[key] = (item, covered)     # keep (and show) an uncovered report
        for key, (item, covered) in by_key.items():
            if covered:
                # Positive evidence only: the same behavior re-reported with a
                # valid citation, and every source fully read. Absence of a
                # report never clears a finding (a parse gap must not hide one).
                if complete and not truncated:
                    self.store.resolve_finding(key, now)
                continue
            if self.store.upsert_finding(
                    key, "UNAPPROVED_ADDED_BEHAVIOR", intent_id=intent["intent_id"], task_ref=intent["task_ref"],
                    feature_id=(intent["feature_ids"] or [None])[0], repo=intent["repo"],
                    detail={"added": redact(item)[:300], "route_to": intent["owner"],
                            "evidence": {"task": intent["task_ref"],
                                         "prs": [f"{p['repo']}#{p['number']}" for p in prs]},
                            "why": "user-visible behavior added beyond the owner's request, with no criterion "
                                   "or approval ref; the owner decides, nothing is blocked"},
                    now=now):
                new.append(key)

    def withheld(self, feature_id: str) -> list[str]:
        """Open silent-loss findings that keep a feature from verified."""
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute(f"SELECT finding_key FROM findings WHERE feature_id = ? AND state != 'resolved' "
                             f"AND kind IN ({','.join('?' * len(REGRESSION_KINDS))})",
                             (feature_id, *sorted(REGRESSION_KINDS))).fetchall()
        return [r["finding_key"] for r in rows]

    # -- 3. reconciliation (timer fallback) -------------------------------------
    def _scan(self, source: str, db: Path | None, budget_end: float, limit: int,
              lease_holder: str | None = None) -> tuple[int, int]:
        """Incremental: rows changed since the persisted cursor, oldest first."""
        if db is None or not db.exists():
            return 0, 0
        table, id_col = ("direct_tasks", "task_id") if source == "direct" else ("muse_tasks", "id")
        done_col = "completed_at" if source == "direct" else None
        cursor = self.store.cursor(f"scan:{source}")
        after_ts, after_id = float(cursor.get("ts", 0.0)), str(cursor.get("id", ""))
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                f"SELECT * FROM {table} WHERE updated_at > ? OR (updated_at = ? AND {id_col} > ?) "
                f"ORDER BY updated_at, {id_col} LIMIT ?", (after_ts, after_ts, after_id, limit)).fetchall()
        finally:
            connection.close()
        found = self._lookback(source, db, table, id_col, after_ts, budget_end, lease_holder)
        scanned = 0
        for row in rows:
            if self.clock() > budget_end:
                break
            item = dict(row)
            ref = item[id_col]
            try:
                ok, got = self._process_row(source, item, id_col, lease_holder)
            except _LeaseLost:
                raise
            except Exception:  # noqa: BLE001 -- counted like any failure, never an endless stall
                _log.exception("SpecGuard could not process %s row", source)
                ok, got = False, 0
            found += got
            if not ok:
                if not self._row_failed(source, ref, float(item.get("updated_at") or 0)):
                    break       # transient: the cursor stays before this row, retried next cycle
            scanned += 1
            if not self.store.set_cursor(f"scan:{source}", {"ts": float(item["updated_at"] or 0), "id": ref},
                                         lease=("reconcile", lease_holder) if lease_holder else None,
                                         now=self.clock()):
                break           # lost the lease: a newer run owns progress
        return scanned, found

    ROW_FAILURE_BUDGET = 3
    LOOKBACK_SECONDS = 600.0
    SWEEP_DAYS = 7

    def _process_row(self, source: str, item: dict[str, Any], id_col: str,
                     lease_holder: str | None) -> tuple[bool, int]:
        """Trace one task row; idempotent (safe to see a row twice)."""
        found = 0
        done_col = "completed_at" if source == "direct" else None
        ref = item[id_col]
        created = float(item.get("created_at") or 0) if not isinstance(item.get("created_at"), str) else 0.0
        if source == "direct":
            terminal = item.get(done_col) is not None
            outcome = item.get("state")
        else:
            terminal = item.get("status") in ("done", "failed", "cancelled", "rejected")
            outcome = {"done": "DONE", "failed": "FAILED"}.get(item.get("status"), str(item.get("status")).upper())
        intent = self.store.intent_by_task(ref)
        if intent is not None and intent.get("matched_at") is None:
            self._rematch(intent)            # intake was interrupted: finish matching / duplicate merge
        if intent is None and source == "muse" and (created >= self.config.trace_since or not created):
            # Muse ingress fallback: the row itself carries the request.
            meta = _safe_json(item.get("context"))
            meta["acceptance"] = _merge_acceptance(meta.get("acceptance"), _safe_json_list(item.get("acceptance")))
            advisory = self.on_intake(source=f"{item.get('source') or UNKNOWN}->muse",
                                      request_key=f"muse:{ref}", task_ref=ref,
                                      target=f"muse/{ref}", text=item.get("prompt"),
                                      title=item.get("title"), metadata=meta,
                                      started_at=created or None)
            if advisory.get("error"):
                return False, found     # intake failed
            intent = self.store.intent_by_task(ref)   # None for an orphan: kept in `orphans`
        if terminal:
            if intent is None:
                if created and created < self.config.trace_since:
                    pass  # historical: counted by the daily audit, never judged
                elif outcome == "DONE":
                    if self.store.upsert_finding(f"UNTRACED_TASK:{ref}", "UNTRACED_TASK", intent_id=None,
                                                 task_ref=ref, feature_id=None, repo=None,
                                                 detail={"source": source, "why": "completed with no "
                                                         "recorded intent; link unknown, not assumed"},
                                                 now=self.clock()):
                        found += 1
            else:
                # Every settled task (original or amending) is recorded;
                # an unchanged settlement returns at once.
                self._keep_lease(lease_holder)
                result = self.on_task_settled(ref, outcome=str(outcome),
                                              completed_at=item.get(done_col) if done_col else None,
                                              reason=item.get("reason") or item.get("result_md"))
                if (result or {}).get("failed"):
                    return False, found     # not recorded
                found += len((result or {}).get("new_findings") or [])
        self.store.mark_seen(source, ref, float(item.get("updated_at") or 0))
        return True, found

    def _row_failed(self, source: str, ref: str, row_updated_at: float, *, give_up_marks_seen: bool = False) -> int:
        """Count a failure; after ROW_FAILURE_BUDGET the row is surfaced as
        INTAKE_FAILED (routed to its owner) and passed, so no failing row
        can starve later ones. Returns 1 when it gave up, else 0."""
        failures = int(self.store.cursor(f"fail:{source}:{ref}").get("n", 0)) + 1
        self.store.set_cursor(f"fail:{source}:{ref}", {"n": failures})
        if failures < self.ROW_FAILURE_BUDGET:
            return 0
        self.store.upsert_finding(f"INTAKE_FAILED:{source}:{ref}", "INTAKE_FAILED", intent_id=None,
                                  task_ref=ref, feature_id=None, repo=None,
                                  detail={"source": source, "attempts": failures,
                                          "why": "this task could not be traced after repeated attempts; "
                                                 "its request is in the task registry"}, now=self.clock())
        if give_up_marks_seen:
            self.store.mark_seen(source, ref, row_updated_at)
        return 1

    def _lookback(self, source: str, db: Path, table: str, id_col: str, after_ts: float, budget_end: float,
                  lease_holder: str | None) -> int:
        """Rows whose `updated_at` landed at or behind the cursor after it
        moved (a writer stamped the time before its commit) are re-read from
        a short window; processing is idempotent and the cursor is not moved."""
        if not after_ts:
            return 0
        found = 0
        page_ts, page_id = after_ts - self.LOOKBACK_SECONDS, ""
        rows: list[Any] = []
        while self.clock() <= budget_end:
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                page = connection.execute(
                    f"SELECT * FROM {table} WHERE (updated_at > ? OR (updated_at = ? AND {id_col} > ?)) "
                    f"AND updated_at <= ? ORDER BY updated_at, {id_col} LIMIT 200",
                    (page_ts, page_ts, page_id, after_ts)).fetchall()
            finally:
                connection.close()
            if not page:
                break
            rows.extend(page)
            page_ts, page_id = float(page[-1]["updated_at"] or 0), page[-1][id_col]
            if len(page) < 200 or len(rows) >= 2000:
                break
        for row in rows:
            if self.clock() > budget_end:
                break
            try:
                ok, got = self._process_row(source, dict(row), id_col, lease_holder)
            except _LeaseLost:
                raise
            except Exception:  # noqa: BLE001 -- the main pass accounts for persistent failures
                continue
            found += got
        return found


    def _sweep(self, source: str, db: Path | None, budget_end: float, limit: int, holder: str | None) -> int:
        """Daily backstop: every row of the last SWEEP_DAYS behind the scan
        cursor that SpecGuard never traced at its current version (a writer
        stamped `updated_at` before its commit and the scan had moved on) is
        traced now, oldest first (the next to leave the window goes first).
        Only unseen rows cost work, so heavy inflow never stops it reaching
        an old row."""
        if db is None or not db.exists():
            return 0
        table, id_col = ("direct_tasks", "task_id") if source == "direct" else ("muse_tasks", "id")
        scan_ts = float(self.store.cursor(f"scan:{source}").get("ts", 0.0))
        if not scan_ts:
            return 0
        floor = scan_ts - self.SWEEP_DAYS * 86400
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            # ids and stamps only (cheap): the whole window, never a capped head of it
            keys = connection.execute(f"SELECT {id_col}, updated_at FROM {table} WHERE updated_at > ? AND "
                                      f"updated_at <= ? ORDER BY updated_at", (floor, scan_ts)).fetchall()
        finally:
            connection.close()
        missing = self.store.unseen(source, [(ref, float(ts or 0)) for ref, ts in keys])
        found = 0
        for ref in [ref for ref, _ in keys if ref in missing][:limit]:
            if self.clock() > budget_end:
                break
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                row = connection.execute(f"SELECT * FROM {table} WHERE {id_col} = ?", (ref,)).fetchone()
            finally:
                connection.close()
            if row is None:
                continue
            try:
                ok, got = self._process_row(source, dict(row), id_col, holder)
            except _LeaseLost:
                raise
            except Exception:  # noqa: BLE001
                ok, got = False, 0
            found += got
            if not ok:
                found += self._row_failed(source, ref, float(row["updated_at"] or 0), give_up_marks_seen=True)
        return found

    LEASE_MIN_TTL = 600.0

    def _lease_ttl(self) -> float:
        return max(self.LEASE_MIN_TTL, self.config.budget_seconds * 3 + 120)

    def _keep_lease(self, holder: str | None) -> None:
        """Renew before every unit of work that may call out; a lost lease
        ends the run (another run owns progress now)."""
        if holder is not None and not self.store.renew_lease("reconcile", holder, self._lease_ttl(), self.clock()):
            raise _LeaseLost()

    def run_cycle(self, *, kind: str = "cycle") -> dict[str, Any]:
        now = self.clock()
        run = {"run_id": "run_" + uuid.uuid4().hex[:12], "kind": kind, "started_at": now,
               "finished_at": None, "status": "running", "scanned": 0, "findings_new": 0, "error": None}
        holder = f"{self.holder}:{run['run_id']}"    # per run: no re-entry, even in-process
        # TTL covers the budget plus the slowest single evidence call; the
        # scan renews it per batch and every cursor write checks ownership.
        if not self.store.acquire_lease("reconcile", holder, self._lease_ttl(), now):
            return {**run, "status": "skipped_overlap"}
        try:
            budget_end = now + self.config.budget_seconds
            limit = self.config.daily_batch_limit if kind == "daily" else self.config.batch_limit
            for source, db in (("direct", self.direct_db), ("muse", self.muse_db)):
                scanned, found = self._scan(source, db, budget_end, limit, lease_holder=holder)
                self._keep_lease(holder)
                run["scanned"] += scanned
                run["findings_new"] += found
            retried = self._retry_pending(budget_end, limit, holder)
            run["findings_new"] += retried
            if kind == "daily":
                run["findings_new"] += self._integrity_audit(budget_end, limit, holder)
            if self.config.mode == "propose":
                self._keep_lease(holder)
                self._dispatch_gaps(limit=20)
            run["status"] = "ok"
        except _LeaseLost:
            run["status"], run["error"] = "lease_lost", "another run took over; stopped without writing"
        except Exception as exc:  # noqa: BLE001 -- recorded, retried with backoff by the loop
            run["status"], run["error"] = "error", f"{type(exc).__name__}: {exc}"[:400]
        finally:
            run["finished_at"] = self.clock()
            self.store.record_run(run)
            self.store.release_lease("reconcile", holder)
        return run

    def _retry_pending(self, budget_end: float, limit: int, holder: str | None = None) -> int:
        """Completed intents whose evidence was unavailable (offline, gh down)."""
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute("SELECT intent_id FROM intents WHERE completed_at IS NOT NULL AND evaluated_at "
                             "IS NULL AND eval_attempts < ? ORDER BY completed_at LIMIT ?",
                             (self.config.max_eval_attempts, limit)).fetchall()
        found = 0
        for row in rows:
            if self.clock() > budget_end:
                break
            self._keep_lease(holder)
            found += len(self.evaluate(row["intent_id"]).get("new_findings") or [])
        return found

    def _page(self, name: str, query: str, params: tuple, limit: int,
              holder: str | None = None) -> list[sqlite3.Row]:
        """Rotating pagination over (created_at, intent_id): every row is
        reached within a few audits, the oldest never starve the rest."""
        position = self.store.cursor(name)
        after_ts, after_id = float(position.get("ts", 0.0)), str(position.get("id", ""))
        with self.store._tx(write=False) as c:  # noqa: SLF001
            rows = c.execute(query + " AND (created_at > ? OR (created_at = ? AND intent_id > ?)) "
                             "ORDER BY created_at, intent_id LIMIT ?",
                             (*params, after_ts, after_ts, after_id, limit)).fetchall()
        if not rows and position:
            # wrapped: the next audit starts over (only while this run owns the lease)
            self.store.set_cursor(name, {}, lease=("reconcile", holder) if holder else None, now=self.clock())
        return rows

    def _integrity_audit(self, budget_end: float, limit: int, holder: str | None = None) -> int:
        """Daily, bounded: stale open intents and spec feature-id integrity."""
        now, found = self.clock(), 0
        stale = self._page("audit:stale", "SELECT intent_id, task_ref, repo, created_at FROM intents WHERE "
                           "state = 'open' AND completed_at IS NULL AND created_at < ?", (now - 14 * 86400,), limit,
                           holder)
        for row in stale:
            if self.clock() > budget_end:
                break
            self._keep_lease(holder)
            if self.store.upsert_finding(f"STALE_INTENT:{row['intent_id']}", "STALE_INTENT",
                                         intent_id=row["intent_id"], task_ref=row["task_ref"], feature_id=None,
                                         repo=row["repo"], detail={"why": "open for more than 14 days with no "
                                                                   "completion; verify the task still exists"},
                                         now=now):
                found += 1
            self.store.set_cursor("audit:stale", {"ts": row["created_at"], "id": row["intent_id"]},
                                  lease=("reconcile", holder) if holder else None, now=self.clock())
        found += self._orphan_audit(budget_end, limit, now, holder)
        for repo in self.config.repos:
            if self.clock() > budget_end:
                break
            spec = self.spec(repo)
            if spec is None:
                error = (self._specs.get(repo) or (0, None, "not loaded"))[2]
                if self.store.upsert_finding(f"SPEC_UNAVAILABLE:{repo}", "SPEC_UNAVAILABLE", intent_id=None,
                                             task_ref=None, feature_id=None, repo=repo,
                                             detail={"error": error}, now=now):
                    found += 1
            else:
                self.store.resolve_finding(f"SPEC_UNAVAILABLE:{repo}", now)
                found += self._coverage_audit(repo, spec, now)
        return found

    def _task_exists(self, ref: str) -> bool | None:
        """True/False when a task DB answers; None when none can be read."""
        answered = False
        for db, table, col in ((self.direct_db, "direct_tasks", "task_id"), (self.muse_db, "muse_tasks", "id")):
            if db is None or not db.exists():
                continue
            connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                answered = True
                if connection.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (ref,)).fetchone():
                    return True
            finally:
                connection.close()
        return False if answered else None

    def _orphan_audit(self, budget_end: float, limit: int, now: float, holder: str | None = None) -> int:
        """Requests whose task never existed (or vanished) are kept and routed,
        never dropped -- survives restart/compact/handoff because it reads
        only the durable stores."""
        found = 0
        for source, db in (("direct", self.direct_db), ("muse", self.muse_db)):
            found += self._sweep(source, db, budget_end, limit, holder)
        rows = self._page("audit:orphans", "SELECT intent_id, task_ref, repo, owner, request_preview, created_at "
                          "FROM intents WHERE state IN ('open', 'duplicate') AND created_at < ?", (now - 3600,), limit,
                          holder)
        for row in rows:
            if self.clock() > budget_end:
                break
            self._keep_lease(holder)
            exists = self._task_exists(row["task_ref"]) if row["task_ref"] else False
            key = f"ORPHAN_REQUEST:intent:{row['intent_id']}"
            if exists is False:
                if self.store.upsert_finding(key, "ORPHAN_REQUEST", intent_id=row["intent_id"],
                                             task_ref=row["task_ref"], feature_id=None, repo=row["repo"],
                                             detail={"route_to": row["owner"], "request_preview":
                                                     row["request_preview"], "why": "recorded request with no "
                                                     "task in any registry"}, now=now):
                    found += 1
            elif exists:
                self.store.resolve_finding(key, now)
            # Advance only after the row is fully handled.
            self.store.set_cursor("audit:orphans", {"ts": row["created_at"], "id": row["intent_id"]},
                                  lease=("reconcile", holder) if holder else None, now=self.clock())
        return found

    def _coverage_audit(self, repo: str, spec: RepoSpec, now: float) -> int:
        """Spec features with no inventory entry or no test: one summary."""
        inventory_path = spec.manifest.get("inventory")
        root = self.config.repos.get(repo)
        features: dict[str, Any] = {}
        if inventory_path and root and (Path(root) / inventory_path).is_file():
            try:
                features = json.loads((Path(root) / inventory_path).read_text(encoding="utf-8")).get("features") or {}
            except (OSError, ValueError):
                features = {}
        uncovered = sorted(fid for fid, f in spec.features.items()
                           if f.lifecycle not in (None, "requested") and not (features.get(fid) or {}).get("tests"))
        key = f"UNCOVERED_FEATURES:{repo}"
        if not uncovered:
            self.store.resolve_finding(key, now)
            return 0
        return int(self.store.upsert_finding(key, "UNCOVERED_FEATURES", intent_id=None, task_ref=None,
                                             feature_id=None, repo=repo,
                                             detail={"count": len(uncovered), "features": uncovered[:200],
                                                     "of": len(spec.features)}, now=now))

    def _dispatch_gaps(self, limit: int) -> int:
        """propose mode only: one Muse task per real gap, idempotent."""
        if self.muse_submit is None:
            return 0
        attempts = 0
        sent = 0
        for item in self.store.findings(state="proposed", action="ask_muse", limit=limit):
            if attempts >= limit:
                break
            attempts += 1       # failures count too: at most `limit` submissions per cycle
            prompt = (f"SpecGuard finding {item['kind']} ({item['severity']}) for "
                      f"{item['repo'] or UNKNOWN} task {item['task_ref'] or UNKNOWN}. Verify against the "
                      f"evidence and, only if confirmed, update the repo's existing spec/changelog/test entry "
                      f"through the normal docs PR path. Detail: "
                      f"{json.dumps(item['detail'], ensure_ascii=False)[:1500]}")
            try:
                result = self.muse_submit(title=f"steward: {item['kind']} {item['task_ref'] or ''}".strip(),
                                          prompt=redact(prompt), source="steward",
                                          idempotency_key=f"steward:{item['finding_key']}")
            except Exception:  # noqa: BLE001 -- stays proposed; next cycle retries
                _log.exception("steward dispatch failed")
                continue
            ref = (result or {}).get("id") if isinstance(result, dict) else str(result)
            if self.store.mark_dispatched(item["finding_key"], str(ref), self.clock()):
                sent += 1
        return sent

    # -- 3b. release inventory ------------------------------------------------------
    def approved_retirements(self, repo: str) -> dict[str, str]:
        """Only retirements the release owner recorded explicitly
        (`terminal-mcp-specguard retire`). A retire intent, a diff or a PR
        text never counts: deletion approval is never inferred."""
        return self.store.retirements(repo)

    def accept_release(self, repo: str, ref: str, by: str) -> str:
        root = self.config.repos.get(repo)
        sha = git_rev(root, ref) if root else None
        if sha is None:
            raise ValueError(f"cannot resolve {ref!r} in the configured checkout of {repo}")
        self.store.accept_release(repo, sha, by, self.clock())
        return sha

    def check_release(self, repo: str, head_ref: str, base_ref: str | None = None) -> dict[str, Any]:
        root = self.config.repos.get(repo)
        base = base_ref or self.store.last_release(repo)
        if not root or not base:
            return {"error": "NO_ACCEPTED_RELEASE" if root else "REPO_NOT_CONFIGURED", "repo": repo}
        result = check_candidate(root, base, head_ref, approved_retirements=self.approved_retirements(repo))
        if result.get("error"):
            return {**result, "repo": repo}
        now, seen = self.clock(), set()
        for item in result["findings"]:
            key = f"{item['kind']}:{repo}:{item['feature_id']}:{item['item']}"
            seen.add(key)
            self.store.upsert_finding(key, item["kind"], intent_id=None, task_ref=None,
                                      feature_id=item["feature_id"], repo=repo,
                                      detail={**item["detail"], "route_to": item["route_to"]}, now=now)
        # Recovery: what is no longer detected for this repo is resolved.
        with self.store._tx() as c:  # noqa: SLF001
            open_keys = [r["finding_key"] for r in c.execute(
                f"SELECT finding_key FROM findings WHERE repo = ? AND state != 'resolved' AND intent_id IS NULL "
                f"AND kind IN ({','.join('?' * len(REGRESSION_KINDS))})", (repo, *sorted(REGRESSION_KINDS)))]
        for key in open_keys:
            if key not in seen:
                self.store.resolve_finding(key, now)
        return {**result, "repo": repo}

    # -- 4. health + report -------------------------------------------------------
    def health(self) -> dict[str, Any]:
        runs = self.store.last_runs(20)
        last_ok = next((r for r in runs if r["status"] == "ok"), None)
        errors = [r for r in runs[:5] if r["status"] == "error"]
        lag = (self.clock() - last_ok["finished_at"]) if last_ok else None
        status = "OFF" if not self.config.enabled else (
            "DEGRADED" if errors or lag is None or lag > 3 * self.config.interval_seconds else "OK")
        return {"name": PRODUCT_NAME, "aliases": list(ALIASES), "policy": POLICY_VERSION, "status": status, "mode": self.config.mode,
                "interval_seconds": self.config.interval_seconds, "last_ok_run": last_ok,
                "lag_seconds": lag, "recent_errors": [r["error"] for r in errors],
                "cursors": {s: self.store.cursor(f"scan:{s}") for s in ("direct", "muse")},
                **self.store.counts()}

    def task_view(self, task_ref: str) -> dict[str, Any] | None:
        """Read-only SpecGuard summary for one task (status surfaces)."""
        intent = self.store.intent_by_task(task_ref)
        if intent is None:
            return {"name": PRODUCT_NAME, "traced": False}
        findings = self.store.findings(intent_id=intent["intent_id"], open_only=True, limit=500)
        return {"name": PRODUCT_NAME, "traced": True, "intent_id": intent["intent_id"],
                "version": intent["version"], "repo": intent["repo"], "feature_ids": intent["feature_ids"],
                "change_labels": intent["change_labels"], "duplicate_of": intent["duplicate_of"],
                "criteria": len(self.store.criteria_of(intent["intent_id"])),
                "open_findings": sorted({f["kind"] for f in findings}), "mode": self.config.mode}

    def report(self, limit: int = 500) -> dict[str, Any]:
        findings = self.store.findings(limit=limit, open_only=True)
        withheld = sorted({f["feature_id"] for f in findings if f["state"] != "resolved"
                           and f["kind"] in REGRESSION_KINDS and f["feature_id"]})
        return {"health": self.health(), "withheld_features": withheld,
                "open_findings": [f for f in findings if f["state"] != "resolved"],
                "ask_muse": [f["finding_key"] for f in findings if f["action"] == "ask_muse"
                             and f["state"] == "proposed"],
                "ask_owner": [f["finding_key"] for f in findings if f["action"] == "ask_owner"
                              and f["state"] == "proposed"]}


def _pr_ref(pr: dict[str, Any]) -> dict[str, Any]:
    """What a finding may keep about a PR: identity and state, never its
    body or file list."""
    return {k: pr.get(k) for k in ("repo", "number", "state", "merged", "head_sha", "merge_sha", "ci")}


def _safe_json_list(value: Any) -> list[Any] | None:
    try:
        return _safe_json_list_inner(value)
    except Exception:  # noqa: BLE001
        return [value] if isinstance(value, str) else None


def _safe_json_list_inner(value: Any) -> list[Any] | None:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return [value]
        return parsed if isinstance(parsed, list) else [value]
    return None


def _safe_json(value: Any) -> dict:
    """Never raises (RecursionError, huge numbers, bad types...)."""
    try:
        return _safe_json_inner(value)
    except Exception:  # noqa: BLE001
        return {}


def _safe_json_inner(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ---------------------------------------------------------------------------
# Timer (same shape as MaintenanceLoop / the janitor sweep)
# ---------------------------------------------------------------------------

class SpecStewardLoop:
    """Interval reconciliation with backoff and a once-a-day audit. A cycle
    never overlaps another (store lease), and a failure backs off rather
    than hammering (60 s doubling, capped at the interval)."""

    def __init__(self, steward: SpecSteward, *, clock: Callable[[], float] = time.time,
                 localtime: Callable[[float], time.struct_time] = time.localtime) -> None:
        self.steward = steward
        self.clock = clock
        self.localtime = localtime
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.failures = 0

    def next_delay(self, run: dict[str, Any]) -> float:
        interval = float(self.steward.config.interval_seconds)
        if run.get("status") == "error":
            self.failures += 1
            return min(60.0 * 2 ** (self.failures - 1), interval)
        self.failures = 0
        return interval

    def due_daily(self) -> bool:
        day = time.strftime("%Y-%m-%d", self.localtime(self.clock()))
        done = self.steward.store.cursor("daily").get("day")
        return done != day and self.localtime(self.clock()).tm_hour >= self.steward.config.daily_audit_hour

    def tick(self) -> dict[str, Any]:
        if self.due_daily():
            run = self.steward.run_cycle(kind="daily")
            if run["status"] == "ok":
                self.steward.store.set_cursor(
                    "daily", {"day": time.strftime("%Y-%m-%d", self.localtime(self.clock()))})
            return run
        return self.steward.run_cycle()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="spec-steward", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        delay = 30.0  # let the controller settle after a restart
        while not self._stop.wait(delay):
            try:
                delay = self.next_delay(self.tick())
            except Exception:  # noqa: BLE001
                _log.exception("spec steward tick failed")
                delay = self.next_delay({"status": "error"})


from .ci_resolver import GhCiResolver, _REPO  # noqa: E402 -- reuse the same allowlist/argv rules


class GhPrResolver(GhCiResolver):
    """Callable(repo, number) -> {state, merged, head_sha, merge_sha, files}
    or None when unknown (not allowlisted, offline, gh error, truncated).
    Read-only `gh api` GETs only; cached per TTL like the CI resolver."""

    def __call__(self, repo: str, number: int) -> dict[str, Any] | None:  # type: ignore[override]
        repo = str(repo or "").strip().lower()
        if not _REPO.match(repo) or repo not in self.allowed or not isinstance(number, int) or number <= 0:
            return None
        key = (repo, f"pr:{number}")
        now = self._clock()
        hit = self._cache.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]  # type: ignore[return-value]
        pr = self._get(f"repos/{repo}/pulls/{number}")
        if not isinstance(pr, dict) or "state" not in pr:
            return None
        files = self._get_list(f"repos/{repo}/pulls/{number}/files?per_page=100")
        if files is None or (len(files) >= 100):
            return None  # unknown or truncated: never judge on a partial diff
        info = {"state": pr.get("state"), "merged": bool(pr.get("merged") or pr.get("merged_at")),
                "head_sha": (pr.get("head") or {}).get("sha"), "merge_sha": pr.get("merge_commit_sha")
                if pr.get("merged") or pr.get("merged_at") else None,
                "files": [f.get("filename") for f in files if isinstance(f, dict) and f.get("filename")],
                "body": str(pr.get("body") or "")[:MAX_PR_BODY]}
        self._cache[key] = (now, info)  # type: ignore[assignment]
        return info

    def _get_list(self, path: str) -> list[Any] | None:
        self.requests += 1
        try:
            done = self._run([self._gh, "api", "--method", "GET", path], capture_output=True, text=True,
                             timeout=self._timeout, check=False, stdin=__import__("subprocess").DEVNULL)
        except Exception:  # noqa: BLE001
            return None
        if getattr(done, "returncode", 1) != 0:
            return None
        try:
            payload = json.loads(done.stdout or "")
        except ValueError:
            return None
        return payload if isinstance(payload, list) else None


def default_steward_path() -> Path:
    import os
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/terminal-mcp/spec_steward.db"
