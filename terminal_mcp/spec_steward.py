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
                              "INVENTORY_ENTRY_REMOVED", "CRITERION_UNCOVERED"})
ASK_KINDS = REGRESSION_KINDS | frozenset({"ORPHAN_REQUEST", "CHANGE_CLASS_MISMATCH",
                       "MISSED_SPEC_UPDATE", "SCOPE_DRIFT", "DUPLICATE_WRITER", "MISSING_FEATURE_LINK",
                       "CI_FAILED", "FALSE_DONE_RISK", "EVIDENCE_MISSING", "STATUS_AHEAD_OF_EVIDENCE"})
OWNER_KINDS = frozenset({"CONFLICTING_SPEC"})
SEVERITY = {"CONFLICTING_SPEC": "high", "FALSE_DONE_RISK": "high", "DUPLICATE_WRITER": "high",
            "STATUS_AHEAD_OF_EVIDENCE": "high", "CI_FAILED": "medium", "MISSED_SPEC_UPDATE": "medium",
            "SCOPE_DRIFT": "medium", "MISSING_FEATURE_LINK": "medium", "EVIDENCE_MISSING": "medium",
            "OVERLAP": "low", "UNKNOWN_FEATURE": "low", "UNTRACED_TASK": "low",
            "IMPACT_UNDECLARED": "info", "PR_NOT_MERGED": "info", "SPEC_UNAVAILABLE": "info",
            "PROPOSED_STATUS": "info", "STALE_INTENT": "low", "UNCOVERED_FEATURES": "info",
            "BEHAVIOR_REMOVED": "high", "BEHAVIOR_DISABLED": "high", "TEST_REMOVED": "high",
            "TEST_SKIPPED": "high", "TEST_WEAKENED": "medium", "MISSING_QA_EVIDENCE": "medium",
            "FEATURE_REMOVED_UNAPPROVED": "high", "INVENTORY_ENTRY_REMOVED": "high",
            "CRITERION_UNCOVERED": "high", "ORPHAN_REQUEST": "high", "CHANGE_CLASS_MISMATCH": "medium"}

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
    r"secret|token|api[_ -]?key|cookie|session[_ -]?id)\b(\s*(?:[:=]|is|là|la)?\s*)([^\s,;]+)")
_LONG_DIGITS = re.compile(r"\b\d{9,}\b")   # phone / account / card numbers


def redact(text: str | None) -> str:
    out = redact_text(text or "")
    out = _CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2) or ' '}<REDACTED>", out)
    return _LONG_DIGITS.sub("<REDACTED_NUMBER>", out)
MAX_BEHAVIOR = 600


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
    pattern = re.compile(r"^\|\s*(" + re.escape(prefix) + r"\d{3,4})\b\s*(.*?)\s*\|(.*)\|\s*$")
    for line in text.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        feature_id, title, rest = match.group(1), match.group(2).strip(" —-:"), match.group(3)
        status = rest.split("|")[-1].strip()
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
    found: list[str] = []
    for text in texts:
        for fid in FEATURE_ID.findall(text or ""):
            if fid not in found:
                found.append(fid)
    return found


_CRIT_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)]|AC\d*[:.)-])\s+(.{6,})$")
_CRIT_WORDS = re.compile(r"(?i)\b(must|must not|never|always|shall|should not|required?|"
                         r"phải|không được|khong duoc|bắt buộc|bat buoc|luôn|luon|cấm|cam)\b")


def criterion_sha(text: str) -> str:
    return hashlib.sha256(" ".join(sorted(intent_tokens(text))).encode()).hexdigest()[:16]


def extract_criteria(text: str | None, declared: Any = None, limit: int = 50) -> list[str]:
    """Acceptance criteria, deterministic: the declared list wins; else
    bullet lines and sentences that state an obligation. Redacted, clipped,
    distinct by normalised wording (reworded duplicates collapse)."""
    items: list[str] = []
    if isinstance(declared, str):
        declared = [declared]
    if isinstance(declared, (list, tuple)) and declared:
        items = [str(x) for x in declared if str(x).strip()]
    else:
        for line in (text or "").splitlines():
            bullet = _CRIT_BULLET.match(line)
            if bullet and _CRIT_WORDS.search(bullet.group(1)):
                items.append(bullet.group(1))
        if not items:
            for sentence in re.split(r"(?<=[.!?;])\s+|\n", text or ""):
                if _CRIT_WORDS.search(sentence) and len(sentence.strip()) >= 12:
                    items.append(sentence)
    out, seen = [], set()
    for item in items:
        clean = redact(item.strip())[:300]
        sha = criterion_sha(clean)
        if clean and sha not in seen:
            seen.add(sha)
            out.append(clean)
    return out[:limit]


def extract_pr_refs(text: str | None, default_repo: str | None) -> list[tuple[str, int]]:
    refs: list[tuple[str, int]] = []
    for repo, number in _PR_URL.findall(text or ""):
        refs.append((repo, int(number)))
    if default_repo and default_repo != UNKNOWN:
        stripped = _PR_URL.sub(" ", text or "")
        for number in _PR_SHORT.findall(stripped):
            refs.append((default_repo, int(number)))
    seen: list[tuple[str, int]] = []
    for ref in refs:
        if ref not in seen:
            seen.append(ref)
    return seen[:10]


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
_SKIP = re.compile(r"(@pytest\.mark\.(skip|xfail)|pytest\.skip\(|\b(?:it|test|describe)\.(?:skip|todo)\(|"
                   r"\bx(?:it|test|describe)\(|@Disabled\b|@Ignore\b|\bt\.skip\(|\{\s*skip\s*:\s*true)")
_ASSERT = re.compile(r"\b(assert\w*|expect\s*\(|should\.|check\w*\(|verify\w*\()")
_TEST_START = re.compile(r"^\s*(?:async\s+)?(?:def\s+test_|(?:it|test|describe)\s*\(|@Test\b|"
                         r"(?:public\s+)?void\s+test)", re.M)


def git_show(repo_root: str | Path, ref: str, path: str, *, runner: Callable[..., Any] | None = None) -> str | None:
    """File content at a ref without touching the working tree; None if absent."""
    import subprocess
    run = runner or subprocess.run
    if not re.fullmatch(r"[\w./@^~:-]{1,200}", ref) or ".." in path or path.startswith("/"):
        return None
    try:
        done = run(["git", "-C", str(repo_root), "show", f"{ref}:{path}"], capture_output=True, text=True,
                   timeout=30, check=False, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return None
    return done.stdout if getattr(done, "returncode", 1) == 0 else None


def git_rev(repo_root: str | Path, ref: str) -> str | None:
    import subprocess
    try:
        done = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                              capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _test_block(text: str, name: str) -> str | None:
    """The named test's source: decorator/annotation lines directly above it,
    its own line, and everything up to the next test declaration."""
    index = text.find(name)
    if index < 0:
        return None
    line_start = text.rfind("\n", 0, index) + 1
    line_end = text.find("\n", index)
    line_end = len(text) if line_end < 0 else line_end + 1
    following = _TEST_START.search(text, line_end)
    end = following.start() if following else min(len(text), index + 6000)
    decorators: list[str] = []
    for line in reversed(text[:line_start].splitlines()):
        if line.strip().startswith("@"):
            decorators.insert(0, line)
        else:
            break
    return "\n".join(decorators + [text[line_start:end]])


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
                    approved_retirements: dict[str, str] | None = None) -> dict[str, Any]:
    """Compare a candidate with the LAST ACCEPTED release's own inventory.

    The base inventory is the contract: entries the candidate deleted from
    its inventory, tests it removed/skipped/weakened, behavior markers it
    removed or disabled, spec rows it dropped, and QA evidence it lacks are
    all flagged even when the candidate's own suite is green. Only an
    explicit, approved retirement exempts a feature; deletion approval is
    never inferred."""
    approved_retirements = approved_retirements or {}
    # An unresolvable ref reads as "every file missing": that must be an
    # error, never a verdict that every feature was removed.
    for label, ref in (("BASE", base_ref), ("HEAD", head_ref)):
        if git_rev(repo_root, ref) is None:
            return {"error": f"{label}_REF_UNRESOLVED", "ref": ref, "findings": [], "withheld": []}
    manifest_text = git_show(repo_root, base_ref, MANIFEST_PATH)
    if manifest_text is None:
        return {"error": "BASE_MANIFEST_MISSING", "findings": [], "withheld": []}
    manifest = json.loads(manifest_text)
    inventory_path = manifest.get("inventory")
    base_inv = json.loads(git_show(repo_root, base_ref, inventory_path) or "{}") if inventory_path else {}
    if base_inv.get("schema") != INVENTORY_SCHEMA:
        return {"error": "BASE_INVENTORY_MISSING", "findings": [], "withheld": []}
    head_inv = json.loads(git_show(repo_root, head_ref, inventory_path) or "{}")
    head_features = head_inv.get("features") or {}
    base_spec = parse_feature_matrix(git_show(repo_root, base_ref, manifest["spec"]) or "", manifest["feature_prefix"])
    head_spec = parse_feature_matrix(git_show(repo_root, head_ref, manifest["spec"]) or "", manifest["feature_prefix"])
    head_sha = git_rev(repo_root, head_ref) or head_ref
    findings: list[dict[str, Any]] = []
    retired: dict[str, str] = {}
    for fid, feature in sorted((base_inv.get("features") or {}).items()):
        if fid in approved_retirements:
            retired[fid] = approved_retirements[fid]
            continue
        owner = feature.get("owner") or UNKNOWN

        def flag(kind: str, item: str, detail: dict[str, Any]) -> None:
            findings.append({"kind": kind, "feature_id": fid, "item": item, "route_to": owner,
                             "detail": {**detail, "expected": redact(str(feature.get("expected") or ""))[:300],
                                        "base": base_ref, "head": head_sha}})

        if fid not in head_features:
            flag("INVENTORY_ENTRY_REMOVED", "inventory", {"why": "the candidate dropped this feature's "
                                                          "inventory entry"})
        if fid in base_spec:
            row = head_spec.get(fid)
            if row is None or row.status_text.upper().startswith(("DEPRECATED", "RETIRED", "REMOVED")):
                flag("FEATURE_REMOVED_UNAPPROVED", "spec", {"base_status": base_spec[fid].status_text,
                                                            "head_status": row.status_text if row else None})
        for test in feature.get("tests") or []:
            path, name = test.get("path"), test.get("name")
            item = f"test:{path}::{name}"
            head_text = git_show(repo_root, head_ref, path)
            head_block = _test_block(head_text, name) if head_text and name else None
            if head_block is None:
                flag("TEST_REMOVED", item, {"test": test})
                continue
            if _SKIP.search(head_block):
                flag("TEST_SKIPPED", item, {"test": test})
            base_block = _test_block(git_show(repo_root, base_ref, path) or "", name) or ""
            if len(_ASSERT.findall(head_block)) < len(_ASSERT.findall(base_block)):
                flag("TEST_WEAKENED", item, {"test": test, "base_assertions": len(_ASSERT.findall(base_block)),
                                             "head_assertions": len(_ASSERT.findall(head_block))})
        for marker in feature.get("markers") or []:
            path, needle = marker.get("path"), marker.get("contains")
            item = f"marker:{path}::{needle}"
            text = git_show(repo_root, head_ref, path)
            if text is None or not needle or needle not in text:
                flag("BEHAVIOR_REMOVED", item, {"marker": marker})
            elif marker.get("disabled_if") and re.search(marker["disabled_if"], text):
                flag("BEHAVIOR_DISABLED", item, {"marker": marker})
        if feature.get("qa_required"):
            qa = (head_inv.get("qa_evidence") or {}).get(fid) or {}
            ref = str(qa.get("ref") or "")
            if not _qa_names_candidate(repo_root, ref, head_sha, inventory_path):
                flag("MISSING_QA_EVIDENCE", "qa", {"qa_evidence": qa or None,
                                                   "why": "QA evidence must name this exact candidate"})
    return {"base": base_ref, "head": head_sha, "findings": findings, "retired": retired,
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


class StewardStore:
    def __init__(self, path: str | Path) -> None:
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
    def _tx(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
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
        with self._tx() as c:
            row = c.execute("SELECT i.* FROM intent_requests r JOIN intents i ON i.intent_id = r.intent_id "
                            "WHERE r.source = ? AND r.request_key = ?", (source, request_key)).fetchone()
        return self._intent(row)

    def intent_by_task(self, task_ref: str) -> dict[str, Any] | None:
        with self._tx() as c:
            row = c.execute("SELECT * FROM intents WHERE task_ref = ? ORDER BY created_at LIMIT 1",
                            (task_ref,)).fetchone()
            if row is None:
                row = c.execute("SELECT i.* FROM intent_requests r JOIN intents i ON i.intent_id = r.intent_id "
                                "WHERE r.task_ref = ? LIMIT 1", (task_ref,)).fetchone()
        return self._intent(row)

    def open_intents(self, repo: str, limit: int = 500) -> list[dict[str, Any]]:
        with self._tx() as c:
            rows = c.execute("SELECT * FROM intents WHERE state = 'open' AND repo = ? "
                             "ORDER BY created_at LIMIT ?", (repo, limit)).fetchall()
        return [self._intent(r) for r in rows]

    def insert_intent(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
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
            stored = c.execute("SELECT * FROM intents WHERE intent_id = ?", (record["intent_id"],)).fetchone()
        return self._intent(stored), True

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
                    preview: str, sha: str, kind: str, now: float) -> tuple[str | None, int]:
        """Record one more request against an intent and bump its version.
        Idempotent per (source, request_key): (None, version) on replay."""
        with self._tx() as c:
            row = c.execute("SELECT receipt_id, version FROM intent_requests WHERE source = ? AND "
                            "request_key = ?", (source, request_key)).fetchone()
            if row is not None:
                return None, row["version"]
            version = c.execute("SELECT version FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()[0] + 1
            receipt = "rcp_" + uuid.uuid4().hex[:12]
            c.execute("UPDATE intents SET version = ?, updated_at = ? WHERE intent_id = ?", (version, now, intent_id))
            c.execute("INSERT INTO intent_requests (intent_id, source, request_key, task_ref, received_at, "
                      "request_preview, receipt_id, version, kind, request_sha256) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (intent_id, source, request_key, task_ref, now, preview, receipt, version, kind, sha))
        return receipt, version

    def add_criteria(self, intent_id: str, version: int, items: list[str], receipt_id: str,
                     now: float) -> list[str]:
        """Distinct criteria only (by normalised wording); returns new IDs."""
        added: list[str] = []
        with self._tx() as c:
            count = c.execute("SELECT COUNT(*) FROM criteria WHERE intent_id = ?", (intent_id,)).fetchone()[0]
            for text in items:
                sha = criterion_sha(text)
                if c.execute("SELECT 1 FROM criteria WHERE intent_id = ? AND sha = ?", (intent_id, sha)).fetchone():
                    continue
                count += 1
                cid = f"{intent_id}.ac{count}"
                c.execute("INSERT INTO criteria (criterion_id, intent_id, version, sha, text, receipt_id, "
                          "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, intent_id, version, sha, text,
                                                                       receipt_id, now))
                added.append(cid)
        return added

    def criteria_of(self, intent_id: str, *, active_only: bool = True) -> list[dict[str, Any]]:
        with self._tx() as c:
            rows = c.execute("SELECT * FROM criteria WHERE intent_id = ?" +
                             (" AND state = 'active'" if active_only else "") + " ORDER BY created_at, "
                             "criterion_id", (intent_id,)).fetchall()
        return [dict(r) for r in rows]

    def retire_criterion(self, criterion_id: str, approval_ref: str, now: float) -> bool:
        if not approval_ref:
            raise ValueError("retiring a criterion needs an explicit approval reference")
        with self._tx() as c:
            cur = c.execute("UPDATE criteria SET state = 'retired', retired_ref = ? WHERE criterion_id = ? "
                            "AND state = 'active'", (approval_ref, criterion_id))
        return cur.rowcount == 1

    def accept_release(self, repo: str, ref: str, by: str, now: float) -> None:
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO releases (repo, ref, accepted_at, accepted_by) VALUES (?, ?, ?, ?)",
                      (repo, ref, now, by))

    def last_release(self, repo: str) -> str | None:
        with self._tx() as c:
            row = c.execute("SELECT ref FROM releases WHERE repo = ? ORDER BY accepted_at DESC LIMIT 1",
                            (repo,)).fetchone()
        return row["ref"] if row else None

    def requests_of(self, intent_id: str) -> list[dict[str, Any]]:
        with self._tx() as c:
            rows = c.execute("SELECT * FROM intent_requests WHERE intent_id = ? ORDER BY received_at",
                             (intent_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- findings --------------------------------------------------------------
    def upsert_finding(self, key: str, kind: str, *, intent_id: str | None, task_ref: str | None,
                       feature_id: str | None, repo: str | None, detail: dict[str, Any],
                       now: float) -> bool:
        """One row per finding_key forever; returns True only when new."""
        action = "ask_owner" if kind in OWNER_KINDS else ("ask_muse" if kind in ASK_KINDS else "none")
        body = json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)[:8000]
        with self._tx() as c:
            row = c.execute("SELECT state FROM findings WHERE finding_key = ?", (key,)).fetchone()
            if row is not None:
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

    def findings(self, *, state: str | None = None, limit: int = 500,
                 intent_id: str | None = None, open_only: bool = False) -> list[dict[str, Any]]:
        clauses, params = [], []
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
        with self._tx() as c:
            rows = c.execute(query, params).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    # -- cursors, runs, lease -------------------------------------------------
    def cursor(self, name: str) -> dict[str, Any]:
        with self._tx() as c:
            row = c.execute("SELECT position FROM cursors WHERE name = ?", (name,)).fetchone()
        return json.loads(row["position"]) if row else {}

    def set_cursor(self, name: str, position: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO cursors (name, position, updated_at) VALUES (?, ?, ?) "
                      "ON CONFLICT(name) DO UPDATE SET position = excluded.position, "
                      "updated_at = excluded.updated_at", (name, json.dumps(position), time.time()))

    def acquire_lease(self, name: str, holder: str, ttl: float, now: float) -> bool:
        with self._tx() as c:
            row = c.execute("SELECT holder, expires_at FROM lease WHERE name = ?", (name,)).fetchone()
            if row is not None and row["holder"] != holder and row["expires_at"] > now:
                return False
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
        with self._tx() as c:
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
            _log.exception("spec steward intake failed")
            return {"recorded": False, "error": type(exc).__name__}

    def _intake(self, *, source, request_key, task_ref, target, text, title, metadata, started_at):
        now = self.clock()
        trace = metadata.get("trace") if isinstance(metadata.get("trace"), dict) else metadata
        full = "\n".join(part for part in (title, text) if part)
        key = request_key or (f"task:{task_ref}" if task_ref else
                              "sha:" + hashlib.sha256(full.encode()).hexdigest()[:32])
        if trace.get("amends"):
            return self.on_amendment(source=source, request_key=key, amends=str(trace["amends"]),
                                     text=full, task_ref=task_ref, acceptance=trace.get("acceptance"))
        repo = self._repo_for(target, trace.get("repo"))
        declared = trace.get("feature") or trace.get("features") or []
        declared = [declared] if isinstance(declared, str) else list(declared or [])
        feature_ids = [f for f in declared if isinstance(f, str) and FEATURE_ID.fullmatch(f)]
        for fid in extract_feature_ids(title, text):
            if fid not in feature_ids:
                feature_ids.append(fid)
        behavior = str(trace.get("intended_behavior") or title or (text or "")[:MAX_BEHAVIOR])
        behavior = redact(behavior)[:MAX_BEHAVIOR]
        safe_text = redact((text or "")[:2000])
        impact = normalize_impact(trace.get("impact"))
        exempt = str(trace.get("docs_exempt") or "").lower()
        change_kind = exempt if exempt in {"refactor", "chore", "read_only"} else \
            str(trace.get("change_kind") or ("unknown" if not feature_ids else "behavior"))
        approvals = [str(a)[:80] for a in (trace.get("approvals") or []) if a][:10]
        record = {
            "intent_id": "int_" + uuid.uuid4().hex[:16], "created_at": now, "updated_at": now,
            "source": str(source or UNKNOWN)[:40], "request_key": str(key)[:200],
            "task_ref": task_ref, "parent_ref": str(trace.get("parent") or UNKNOWN)[:120],
            "owner": str(trace.get("owner") or target or UNKNOWN)[:160], "target": target or UNKNOWN,
            "repo": repo, "feature_ids": feature_ids, "intended_behavior": behavior,
            "impact": impact, "tokens": intent_tokens(behavior + " " + safe_text),
            "change_kind": change_kind[:40], "approvals": approvals,
            "change_labels": classify_intake(f"{title or ''}\n{text or ''}\n{behavior}", trace),
            "request_sha256": hashlib.sha256(full.encode()).hexdigest(),
            "request_preview": redact(full)[:MAX_PREVIEW], "state": "open",
            "started_at": started_at or now,
        }
        stored, created = self.store.insert_intent(record)
        advisory: dict[str, Any] = {"recorded": True, "intent_id": stored["intent_id"],
                                    "replayed": not created, "repo": stored["repo"],
                                    "feature_ids": stored["feature_ids"],
                                    "change_labels": stored["change_labels"],
                                    "unknown": sorted(k for k, v in stored["impact"].items() if v == UNKNOWN)}
        if not created:
            return advisory
        receipt = "rcp_" + stored["intent_id"][4:]
        criteria = extract_criteria(text if not title else f"{title}\n{text or ''}", trace.get("acceptance"))
        parent = self._parent_intent(stored["parent_ref"])
        if parent is not None and not trace.get("acceptance"):
            # Muse / agent handoff: the child carries every active criterion of
            # its parent, so a split never drops one silently.
            criteria += [c["text"] for c in self.store.criteria_of(parent["intent_id"])]
        advisory["criteria"] = self.store.add_criteria(stored["intent_id"], 1, criteria, receipt, now)
        duplicate_of, overlaps = None, []
        for other in self.store.open_intents(repo):
            if other["intent_id"] == stored["intent_id"]:
                continue
            verdict = classify_pair(stored, other)
            if verdict == "DUPLICATE" and duplicate_of is None:
                duplicate_of = other
            elif verdict:
                overlaps.append(other["intent_id"])
        if duplicate_of is not None:
            root = duplicate_of["duplicate_of"] or duplicate_of["intent_id"]
            self.store.update_intent(stored["intent_id"], duplicate_of=root, state="duplicate")
            # Dedupe keeps every distinct criterion: the duplicate's request is
            # an amendment of the root (its own receipt, a new version).
            merged = self.on_amendment(source=f"{stored['source']}#dup", request_key=stored["request_key"],
                                       amends=root, text=full, task_ref=task_ref,
                                       acceptance=trace.get("acceptance"), kind="duplicate")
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
            for fid in stored["feature_ids"]:
                if fid not in spec.features:
                    self.store.upsert_finding(f"UNKNOWN_FEATURE:{repo}:{fid}", "UNKNOWN_FEATURE",
                                              intent_id=stored["intent_id"], task_ref=task_ref, feature_id=fid,
                                              repo=repo, detail={"proposal": "add a feature row, status "
                                                                 "REQUESTED, before verified closure"}, now=now)
        return advisory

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
        """A follow-up message, Muse handoff note or duplicate request: a new
        version of an existing intent with its own redacted receipt. A
        follow-up whose intent cannot be found is never dropped: it becomes
        an ORPHAN_REQUEST routed for attachment."""
        now = self.clock()
        preview, sha = redact(text or "")[:MAX_PREVIEW], hashlib.sha256((text or "").encode()).hexdigest()
        intent = self._resolve(amends)
        if intent is None:
            self.store.upsert_finding(
                f"ORPHAN_REQUEST:{source}:{request_key}", "ORPHAN_REQUEST", intent_id=None, task_ref=task_ref,
                feature_id=None, repo=None, detail={"amends": amends[:120], "request_preview": preview,
                                                    "request_sha256": sha, "source": source,
                                                    "why": "follow-up for an intent that is not recorded; "
                                                           "kept here until it is attached"}, now=now)
            return {"recorded": False, "orphan": True, "amends": amends}
        receipt, version = self.store.add_receipt(intent["intent_id"], source=source, request_key=request_key,
                                                  task_ref=task_ref, preview=preview, sha=sha, kind=kind, now=now)
        if receipt is None:
            return {"recorded": True, "replayed": True, "intent_id": intent["intent_id"], "version": version}
        added = self.store.add_criteria(intent["intent_id"], version, extract_criteria(text, acceptance),
                                        receipt, now)
        if added and intent["evaluated_at"] is not None:
            # New criteria after an evaluation: re-check, never assume covered.
            self.store.update_intent(intent["intent_id"], evaluated_at=None, eval_attempts=0)
        return {"recorded": True, "intent_id": intent["intent_id"], "version": version, "receipt": receipt,
                "criteria": added, "kind": kind}

    def link_task(self, intent_id: str, task_ref: str) -> None:
        self.store.update_intent(intent_id, task_ref=task_ref)

    # -- 2. completion (event-driven hook + reconciliation) ----------------------
    def on_task_settled(self, task_ref: str, *, outcome: str, completed_at: float | None,
                        reason: str | None = None) -> dict[str, Any] | None:
        try:
            intent = self.store.intent_by_task(task_ref)
            if intent is None:
                return None
            if intent["completed_at"] is None:
                self.store.update_intent(intent["intent_id"], completed_at=completed_at or self.clock(),
                                         outcome=outcome, evidence={**intent["evidence"],
                                                                     "reason": redact(reason or "")[:400]})
            return self.evaluate(intent["intent_id"])
        except Exception:  # noqa: BLE001 -- never breaks the supervisor tick
            _log.exception("spec steward completion hook failed")
            return None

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
        reason = (intent["evidence"] or {}).get("reason") or ""
        refs = extract_pr_refs(reason + " " + json.dumps(intent["evidence"].get("prs", [])), intent["repo"])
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
                    finding("FALSE_DONE_RISK", {"pr": pr, "why": "task DONE but its PR was closed "
                                                                 "without merging"}, suffix=str(pr["number"]))
                elif not pr.get("merged"):
                    finding("PR_NOT_MERGED", {"pr": pr}, suffix=str(pr["number"]))
                ci = None
                if self.ci_resolver is not None and (pr.get("merge_sha") or pr.get("head_sha")):
                    try:
                        ci = self.ci_resolver(pr["repo"], pr.get("merge_sha") or pr.get("head_sha"))
                    except Exception:  # noqa: BLE001
                        ci = None
                pr["ci"] = ci or UNKNOWN
                if ci == "FAILED":
                    finding("CI_FAILED", {"pr": pr}, suffix=str(pr["number"]))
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
        self.store.update_intent(intent["intent_id"], evidence=evidence, evaluated_at=now,
                                 eval_attempts=intent["eval_attempts"] + 1,
                                 state="closed" if intent["state"] == "open" else intent["state"])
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
            if crit["criterion_id"] in corpus or f"ac:{crit['sha'][:8]}" in corpus:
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

    def withheld(self, feature_id: str) -> list[str]:
        """Open silent-loss findings that keep a feature from verified."""
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute(f"SELECT finding_key FROM findings WHERE feature_id = ? AND state != 'resolved' "
                             f"AND kind IN ({','.join('?' * len(REGRESSION_KINDS))})",
                             (feature_id, *sorted(REGRESSION_KINDS))).fetchall()
        return [r["finding_key"] for r in rows]

    # -- 3. reconciliation (timer fallback) -------------------------------------
    def _scan(self, source: str, db: Path | None, budget_end: float, limit: int) -> tuple[int, int]:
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
        scanned = found = 0
        for row in rows:
            if self.clock() > budget_end:
                break
            item = dict(row)
            ref = item[id_col]
            created = float(item.get("created_at") or 0) if not isinstance(item.get("created_at"), str) else 0.0
            if source == "direct":
                terminal = item.get(done_col) is not None
                outcome = item.get("state")
            else:
                terminal = item.get("status") in ("done", "failed", "cancelled", "rejected")
                outcome = {"done": "DONE", "failed": "FAILED"}.get(item.get("status"), str(item.get("status")).upper())
            intent = self.store.intent_by_task(ref)
            if intent is None and source == "muse" and (created >= self.config.trace_since or not created):
                # Muse ingress fallback: the row itself carries the request.
                advisory = self.on_intake(source=f"{item.get('source') or UNKNOWN}->muse",
                                          request_key=f"muse:{ref}", task_ref=ref,
                                          target=f"muse/{ref}", text=item.get("prompt"),
                                          title=item.get("title"), metadata=_safe_json(item.get("context")),
                                          started_at=created or None)
                intent = self.store.intent_by_task(ref) if advisory.get("recorded") else None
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
                elif intent["evaluated_at"] is None or intent["completed_at"] is None:
                    result = self.on_task_settled(ref, outcome=str(outcome),
                                                  completed_at=item.get(done_col) if done_col else None,
                                                  reason=item.get("reason") or item.get("result_md"))
                    found += len((result or {}).get("new_findings") or [])
            scanned += 1
            self.store.set_cursor(f"scan:{source}", {"ts": float(item["updated_at"] or 0), "id": ref})
        return scanned, found

    def run_cycle(self, *, kind: str = "cycle") -> dict[str, Any]:
        now = self.clock()
        run = {"run_id": "run_" + uuid.uuid4().hex[:12], "kind": kind, "started_at": now,
               "finished_at": None, "status": "running", "scanned": 0, "findings_new": 0, "error": None}
        if not self.store.acquire_lease("reconcile", self.holder, self.config.budget_seconds * 3 + 60, now):
            return {**run, "status": "skipped_overlap"}
        try:
            budget_end = now + self.config.budget_seconds
            limit = self.config.daily_batch_limit if kind == "daily" else self.config.batch_limit
            for source, db in (("direct", self.direct_db), ("muse", self.muse_db)):
                scanned, found = self._scan(source, db, budget_end, limit)
                run["scanned"] += scanned
                run["findings_new"] += found
            retried = self._retry_pending(budget_end, limit)
            run["findings_new"] += retried
            if kind == "daily":
                run["findings_new"] += self._integrity_audit(budget_end, limit)
            if self.config.mode == "propose":
                self._dispatch_gaps(limit=20)
            run["status"] = "ok"
        except Exception as exc:  # noqa: BLE001 -- recorded, retried with backoff by the loop
            run["status"], run["error"] = "error", f"{type(exc).__name__}: {exc}"[:400]
        finally:
            run["finished_at"] = self.clock()
            self.store.record_run(run)
            self.store.release_lease("reconcile", self.holder)
        return run

    def _retry_pending(self, budget_end: float, limit: int) -> int:
        """Completed intents whose evidence was unavailable (offline, gh down)."""
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute("SELECT intent_id FROM intents WHERE completed_at IS NOT NULL AND evaluated_at "
                             "IS NULL AND eval_attempts < ? ORDER BY completed_at LIMIT ?",
                             (self.config.max_eval_attempts, limit)).fetchall()
        found = 0
        for row in rows:
            if self.clock() > budget_end:
                break
            found += len(self.evaluate(row["intent_id"]).get("new_findings") or [])
        return found

    def _integrity_audit(self, budget_end: float, limit: int) -> int:
        """Daily, bounded: stale open intents and spec feature-id integrity."""
        now, found = self.clock(), 0
        with self.store._tx() as c:  # noqa: SLF001
            stale = c.execute("SELECT intent_id, task_ref, repo FROM intents WHERE state = 'open' AND "
                              "completed_at IS NULL AND created_at < ? ORDER BY created_at LIMIT ?",
                              (now - 14 * 86400, limit)).fetchall()
        for row in stale:
            if self.clock() > budget_end:
                break
            if self.store.upsert_finding(f"STALE_INTENT:{row['intent_id']}", "STALE_INTENT",
                                         intent_id=row["intent_id"], task_ref=row["task_ref"], feature_id=None,
                                         repo=row["repo"], detail={"why": "open for more than 14 days with no "
                                                                   "completion; verify the task still exists"},
                                         now=now):
                found += 1
        found += self._orphan_audit(budget_end, limit, now)
        for repo in self.config.repos:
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

    def _orphan_audit(self, budget_end: float, limit: int, now: float) -> int:
        """Requests whose task never existed (or vanished) are kept and routed,
        never dropped -- survives restart/compact/handoff because it reads
        only the durable stores."""
        found = 0
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute("SELECT intent_id, task_ref, repo, owner, request_preview FROM intents WHERE "
                             "state IN ('open', 'duplicate') AND created_at < ? ORDER BY created_at LIMIT ?",
                             (now - 3600, limit)).fetchall()
        for row in rows:
            if self.clock() > budget_end:
                break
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
        sent = 0
        for item in self.store.findings(state="proposed", limit=500):
            if sent >= limit or item["action"] != "ask_muse":
                continue
            prompt = (f"Spec steward finding {item['kind']} ({item['severity']}) for "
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
        """Only intents that explicitly retire a feature AND carry an
        existing approval reference count. Never inferred from a diff."""
        out: dict[str, str] = {}
        with self.store._tx() as c:  # noqa: SLF001
            rows = c.execute("SELECT feature_ids, approvals, intent_id FROM intents WHERE repo = ? AND "
                             "change_kind = 'retire'", (repo,)).fetchall()
        for row in rows:
            approvals = json.loads(row["approvals"])
            if approvals:
                for fid in json.loads(row["feature_ids"]):
                    out[fid] = f"{row['intent_id']}:{approvals[0]}"
        return out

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


def _safe_json(value: Any) -> dict:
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
                "body": str(pr.get("body") or "")[:20000]}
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
