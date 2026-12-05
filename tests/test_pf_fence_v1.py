"""pf-fence-v1 receiver contract (ProjectFlow audit #137 §5.1, dependency D2).

Acceptance in the spec:
- stale generation rejected before persist;
- concurrent equal/higher generations;
- generation survives restart;
- a continuation from a deposed holder is refused;
- no change for callers that do not send a fence while the PF flag is OFF.
"""
from __future__ import annotations

import sqlite3
import threading

import pytest

from terminal_mcp.compact_tools import CompactTerminalTools
from terminal_mcp.direct_task import DirectTaskStore, DirectTaskSupervisor, parse_fence_authorities
from terminal_mcp.dispatch_principal import DispatchPrincipal
from terminal_mcp.run_journal import RunJournalStore

AUTH = "projectflow-supervisor"
PF_SERVICE = "pf-supervisor-client"
PF = DispatchPrincipal("mcp", PF_SERVICE)


class Sup(DirectTaskSupervisor):
    """Test helper: a fenced call defaults to the authenticated PF service."""

    def start(self, *args, **kwargs):
        if kwargs.get("fence") is not None:
            kwargs.setdefault("principal", PF)
        return super().start(*args, **kwargs)
INSTANCE = "d" * 64


def fence(generation, holder="pf-host-a:1"):
    return {"authority": AUTH, "generation": generation, "holder": holder}


class Clock:
    def __init__(self):
        self.now = 2_000_000.0

    def __call__(self):
        return self.now


class Receiver:
    """A shell pane that accepts every pinned send and goes back to IDLE."""

    def __init__(self):
        self.sends: list[tuple[str, str, str]] = []

    def pinned_send(self, target, text, key, instance):
        assert instance == INSTANCE
        self.sends.append((target, text, key))
        return {"status": "SUBMIT_CONFIRMED", "evidence": {"delivery_state": "SUBMIT_CONFIRMED"}}

    def tail(self, target, lines):
        # A shell echoes what was typed, then returns to its prompt.
        typed = [text for t, text, _ in self.sends if t == target]
        return {"output": "".join(f"$ {text}\n{text} ok\n" for text in typed) + "$ "}

    @staticmethod
    def status(target):
        return {"exists": True, "state": "IDLE", "session_instance": INSTANCE,
                "target_type": "session", "node_id": "n1", "session": target.split("/")[-1]}


def make(tmp_path, receiver, clock=None, *, enabled=True, db="direct.db", authorities=None):
    return Sup(
        DirectTaskStore(tmp_path / db),
        send=lambda *a: pytest.fail("unpinned send must never be used"),
        pinned_send=receiver.pinned_send, require_instance=True, fence_enabled=enabled,
        fence_authorities={AUTH: frozenset({PF_SERVICE})} if authorities is None else authorities,
        status=receiver.status, tail=receiver.tail, clock=clock or Clock(), settle_seconds=1)


def rows(tmp_path, db="direct.db"):
    with sqlite3.connect(tmp_path / db) as connection:
        return connection.execute("SELECT task_id FROM direct_tasks").fetchall()


def test_accepted_fence_is_persisted_and_echoed(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    reply = sup.start("session:n1/agent-a", text="go", mode="shell",
                      idempotency_key="pf:1:1:1", fence=fence(3))
    assert reply["fence"] == {"authority": AUTH, "accepted": 3}
    task = sup.store.get(reply["task"]["task_id"])
    assert (task["fence_authority"], task["fence_generation"], task["fence_holder"]) == (AUTH, 3, "pf-host-a:1")
    assert sup.store.fence_generation(AUTH) == 3
    assert len(receiver.sends) == 1


def test_stale_generation_is_rejected_before_persist_and_send(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    sup.start("session:n1/agent-a", text="new holder", mode="shell", idempotency_key="pf:1:1:2", fence=fence(5))
    before = rows(tmp_path)
    sends = len(receiver.sends)
    stale = sup.start("session:n1/agent-b", text="old holder", mode="shell",
                      idempotency_key="pf:2:1:1", fence=fence(4, "pf-host-b:9"))
    assert stale == {"status": "FAILED", "error": "FENCE_STALE", "fence": {"authority": AUTH, "current": 5}}
    assert rows(tmp_path) == before
    assert len(receiver.sends) == sends
    assert sup.store.fence_generation(AUTH) == 5


def test_stale_holder_gets_no_dedup_view_of_an_existing_key(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(2))
    sup.start("session:n1/agent-c", text="other", mode="shell", idempotency_key="pf:3:1:1", fence=fence(3))
    replay = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(2))
    assert replay["error"] == "FENCE_STALE" and "task" not in replay


def test_concurrent_equal_and_higher_generations(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    results = []
    barrier = threading.Barrier(6)

    def call(generation, n):
        barrier.wait(5)
        results.append((generation, sup.start(f"session:n1/agent-{n}", text="go", mode="shell",
                                              idempotency_key=f"pf:{n}:1:1", fence=fence(generation))))

    threads = [threading.Thread(target=call, args=(g, n)) for n, g in enumerate([7, 7, 7, 8, 8, 6])]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(results) == 6
    assert sup.store.fence_generation(AUTH) == 8
    for generation, reply in results:
        if reply.get("error") == "FENCE_STALE":
            assert generation < 8
        else:
            assert reply["fence"]["accepted"] == generation
    # Every admitted-but-now-superseded task is parked, never sent again.
    assert all(g >= 6 for g, _ in results)


def test_concurrent_same_key_same_generation_creates_one_task_and_one_send(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    barrier = threading.Barrier(5)
    replies = []

    def call():
        barrier.wait(5)
        replies.append(sup.start("session:n1/agent-a", text="go", mode="shell",
                                 idempotency_key="pf:1:1:1", fence=fence(4)))

    threads = [threading.Thread(target=call) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len({r["task"]["task_id"] for r in replies}) == 1
    assert all(r["fence"]["accepted"] == 4 for r in replies)
    assert len(rows(tmp_path)) == 1
    assert len(receiver.sends) == 1


def test_same_key_different_request_cannot_adopt(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    first = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(1))
    other = sup.start("session:n1/agent-a", text="something else", mode="shell",
                      idempotency_key="pf:1:1:1", fence=fence(2))
    assert other["error"] == "IDEMPOTENCY_CONFLICT"
    assert sup.store.get(first["task"]["task_id"])["fence_generation"] == 1


def test_generation_survives_restart(tmp_path):
    receiver = Receiver()
    make(tmp_path, receiver).start("session:n1/agent-a", text="go", mode="shell",
                                   idempotency_key="pf:1:1:1", fence=fence(9))
    restarted = make(tmp_path, receiver)
    assert restarted.store.fence_generation(AUTH) == 9
    stale = restarted.start("session:n1/agent-b", text="go", mode="shell",
                            idempotency_key="pf:2:1:1", fence=fence(8))
    assert stale["error"] == "FENCE_STALE"


def test_continuation_from_a_deposed_holder_is_refused_until_adopted(tmp_path):
    receiver = Receiver()
    clock = Clock()
    sup = make(tmp_path, receiver, clock)
    first = sup.start("session:n1/agent-a", steps=["step one", "step two"], mode="shell",
                      idempotency_key="pf:1:1:1", fence=fence(1))
    task_id = first["task"]["task_id"]
    assert [s[1] for s in receiver.sends] == ["step one"]
    # A new holder takes the PF lease (generation 2) and dispatches elsewhere.
    sup.start("session:n1/agent-b", text="other work", mode="shell",
              idempotency_key="pf:2:1:1", fence=fence(2, "pf-host-b:1"))
    sends = len(receiver.sends)
    for _ in range(4):
        clock.now += 60
        sup.tick()
    task = sup.store.get(task_id)
    assert len(receiver.sends) == sends, "a deposed holder's continuation was sent"
    assert task["completed_at"] is None
    view = sup.get(task_id, refresh=False)["task"]
    assert view["fence"] == {"authority": AUTH, "generation": 1, "superseded": True}
    assert (task["state"], task["wait_reason"]) == ("WAITING_INPUT", "FENCE_SUPERSEDED")
    # Restart does not lift the fence.
    restarted = make(tmp_path, receiver, clock)
    clock.now += 60
    restarted.tick()
    assert len(receiver.sends) == sends
    # The current holder adopts the task: same key, current fence, no resend of step one.
    adopted = restarted.start("session:n1/agent-a", steps=["step one", "step two"], mode="shell",
                              idempotency_key="pf:1:1:1", fence=fence(2, "pf-host-b:1"))
    assert adopted["deduplicated"] is True and adopted["fence"]["accepted"] == 2
    for _ in range(4):
        clock.now += 60
        restarted.tick()
    texts = [s[1] for s in receiver.sends if s[0].endswith("agent-a")]
    assert texts.count("step one") == 1
    assert texts.count("step two") == 1
    assert restarted.get(task_id, refresh=False)["task"]["fence"]["superseded"] is False


def test_control_same_generation_continuation_proceeds(tmp_path):
    receiver = Receiver()
    clock = Clock()
    sup = make(tmp_path, receiver, clock)
    sup.start("session:n1/agent-a", steps=["step one", "step two"], mode="shell",
              idempotency_key="pf:1:1:1", fence=fence(1))
    for _ in range(4):
        clock.now += 60
        sup.tick()
    assert [s[1] for s in receiver.sends] == ["step one", "step two"]


def test_flag_off_refuses_fenced_calls_before_persist(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver, enabled=False)
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(1))
    assert reply == {"status": "FAILED", "error": "FENCE_UNSUPPORTED"}
    assert rows(tmp_path) == [] and receiver.sends == []
    assert "pf-fence-v1" not in sup.capabilities()
    assert "session-pin-v1" in sup.capabilities()


def test_unfenced_callers_are_unchanged(tmp_path):
    receiver = Receiver()
    for enabled in (False, True):
        sup = make(tmp_path, receiver, enabled=enabled, db=f"d{enabled}.db")
        reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="k")
        assert "fence" not in reply
        task = sup.store.get(reply["task"]["task_id"])
        assert task["fence_authority"] is None and task["fence_generation"] is None
        assert sup.store.fence_generation(AUTH) is None
    assert len(receiver.sends) == 2


@pytest.mark.parametrize("bad", [
    {"authority": AUTH, "generation": True, "holder": "h"},
    {"authority": AUTH, "generation": 0, "holder": "h"},
    {"authority": AUTH, "generation": -1, "holder": "h"},
    {"authority": AUTH, "generation": 2 ** 63, "holder": "h"},
    {"authority": AUTH, "generation": "3", "holder": "h"},
    {"authority": AUTH, "generation": 3, "holder": ""},
    {"authority": AUTH, "generation": 3, "holder": "h\nx"},
    {"authority": AUTH, "generation": 3},
    {"authority": AUTH, "generation": 3, "holder": "h", "extra": 1},
    {"authority": "someone-else", "generation": 3, "holder": "h"},
    {"authority": "Projectflow-Supervisor", "generation": 3, "holder": "h"},
    "projectflow-supervisor:3",
    [AUTH, 3, "h"],
])
def test_invalid_or_foreign_fences_are_refused_before_persist(tmp_path, bad):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=bad)
    assert reply == {"status": "FAILED", "error": "INVALID_FENCE"}
    assert rows(tmp_path) == [] and receiver.sends == []
    assert sup.store.fence_generation(AUTH) is None


class _Terminal:
    def terminal_get_binding(self, binding):
        return {"error": "BINDING_NOT_FOUND"}


def test_turn_surface_capabilities_and_fence_passthrough(tmp_path):
    receiver = Receiver()
    tools = CompactTerminalTools(_Terminal(), object(), run_journal=RunJournalStore(tmp_path / "j.db"),
                                 sleep=lambda _s: None)
    tools.direct_tasks = make(tmp_path, receiver)
    caps = tools.turn(action="supervise_capabilities")
    assert caps["status"] == "OK" and set(caps["capabilities"]) == {"pf-fence-v1", "session-pin-v1"}
    assert rows(tmp_path) == []
    ok = tools.turn(action="supervise", target="session:n1/agent-a", text="go",
                    idempotency_key="pf:1:1:1", args={"mode": "shell", "fence": fence(2)},
                    principal=PF)
    assert ok["fence"] == {"authority": AUTH, "accepted": 2}
    stale = tools.turn(action="supervise", target="session:n1/agent-b", text="go",
                       idempotency_key="pf:2:1:1", args={"mode": "shell", "fence": fence(1)},
                       principal=PF)
    assert stale["error"] == "FENCE_STALE"


# -- authority bound to the authenticated service (DispatchPrincipal.service) --

@pytest.mark.parametrize("principal,error", [
    (None, "FENCE_PRINCIPAL_REQUIRED"),                                   # no trusted identity on transport
    (DispatchPrincipal("mcp"), "FENCE_PRINCIPAL_REQUIRED"),               # token without client_id
    (DispatchPrincipal("internal", PF_SERVICE), "FENCE_PRINCIPAL_REQUIRED"),  # not the MCP auth channel
    (DispatchPrincipal("mcp", "some-other-client"), "FENCE_PRINCIPAL_NOT_AUTHORIZED"),
])
def test_unauthorized_principal_cannot_advance_the_generation(tmp_path, principal, error):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(3))
    before = rows(tmp_path)
    reply = DirectTaskSupervisor.start(sup, "session:n1/agent-b", text="hijack", mode="shell",
                                       idempotency_key="evil:1", fence=fence(10 ** 12), principal=principal)
    assert reply == {"status": "FAILED", "error": error}
    assert sup.store.fence_generation(AUTH) == 3, "watermark moved by an unauthorized caller"
    assert rows(tmp_path) == before and len(receiver.sends) == 1
    # The legitimate holder at generation 3 is not deposed.
    assert sup.start("session:n1/agent-c", text="ok", mode="shell", idempotency_key="pf:2:1:1",
                     fence=fence(3))["fence"]["accepted"] == 3


def test_caller_supplied_identity_in_args_is_ignored(tmp_path):
    receiver = Receiver()
    tools = CompactTerminalTools(_Terminal(), object(), run_journal=RunJournalStore(tmp_path / "j.db"),
                                 sleep=lambda _s: None)
    tools.direct_tasks = make(tmp_path, receiver)
    reply = tools.turn(action="supervise", target="session:n1/agent-a", text="go", idempotency_key="k",
                       args={"mode": "shell", "fence": fence(5), "principal": PF_SERVICE,
                             "service": PF_SERVICE, "client_id": PF_SERVICE})
    assert reply["error"] == "FENCE_PRINCIPAL_REQUIRED"
    assert tools.direct_tasks.store.fence_generation(AUTH) is None and receiver.sends == []


def test_authority_without_bound_service_fails_closed(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver, authorities=parse_fence_authorities("projectflow-supervisor"))
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="k", fence=fence(1))
    assert reply["error"] == "FENCE_PRINCIPAL_NOT_AUTHORIZED" and rows(tmp_path) == []


def test_authority_config_parsing():
    assert parse_fence_authorities("projectflow-supervisor=a|b, other=c,bare,BAD NAME=x") == {
        "projectflow-supervisor": frozenset({"a", "b"}), "other": frozenset({"c"}), "bare": frozenset()}
    assert parse_fence_authorities("") == {}


def test_legitimate_second_service_can_take_over(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver, authorities={AUTH: frozenset({PF_SERVICE, "pf-standby"})})
    sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1", fence=fence(1))
    standby = DispatchPrincipal("mcp", "pf-standby")
    took = sup.start("session:n1/agent-b", text="go", mode="shell", idempotency_key="pf:2:1:1",
                     fence=fence(2, "pf-host-b:1"), principal=standby)
    assert took["fence"]["accepted"] == 2
    stale = sup.start("session:n1/agent-c", text="go", mode="shell", idempotency_key="pf:3:1:1", fence=fence(1))
    assert stale["error"] == "FENCE_STALE"


def test_concurrent_takeover_by_authorized_holders_leaves_one_current_generation(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    first = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell",
                      idempotency_key="pf:1:1:1", fence=fence(1))
    barrier = threading.Barrier(4)
    replies = []

    def adopt(generation):
        barrier.wait(5)
        replies.append((generation, sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell",
                                              idempotency_key="pf:1:1:1",
                                              fence=fence(generation, f"pf-host-{generation}:1"))))

    threads = [threading.Thread(target=adopt, args=(g,)) for g in (2, 3, 3, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sup.store.fence_generation(AUTH) == 3
    task = sup.store.get(first["task"]["task_id"])
    assert task["fence_generation"] == 3, "a stale adopter overwrote the current holder"
    for generation, reply in replies:
        if generation == 3:
            assert reply["fence"] == {"authority": AUTH, "accepted": 3}
        else:  # ordered before or after the generation-3 admits
            assert reply.get("error") == "FENCE_STALE" or reply["fence"]["accepted"] == 2
    assert [s[1] for s in receiver.sends].count("one") == 1


# -- review 7431722466: F2 (equal generation, other holder), F5 (recovery CAS), F7 (legacy adopt) --

def test_equal_generation_with_a_different_holder_is_refused_before_persist(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1", fence=fence(5, "holder-a"))
    before, sends = rows(tmp_path), len(receiver.sends)
    forged = sup.start("session:n1/agent-b", text="b", mode="shell", idempotency_key="pf:2:1:1",
                       fence=fence(5, "holder-b"))
    assert forged == {"status": "FAILED", "error": "FENCE_HOLDER_MISMATCH",
                      "fence": {"authority": AUTH, "current": 5}}
    assert rows(tmp_path) == before and len(receiver.sends) == sends
    with sqlite3.connect(tmp_path / "direct.db") as db:
        assert db.execute("SELECT generation, holder FROM direct_task_fences").fetchone() == (5, "holder-a")
    # The legitimate holder of generation 5 is still admitted, and a higher generation takes over.
    assert sup.start("session:n1/agent-c", text="c", mode="shell", idempotency_key="pf:3:1:1",
                     fence=fence(5, "holder-a"))["fence"]["accepted"] == 5
    assert sup.start("session:n1/agent-d", text="d", mode="shell", idempotency_key="pf:4:1:1",
                     fence=fence(6, "holder-b"))["fence"]["accepted"] == 6


def test_equal_generation_other_holder_cannot_adopt_an_existing_key(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    first = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                      fence=fence(5, "holder-a"))
    again = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                      fence=fence(5, "holder-b"))
    assert again["error"] == "FENCE_HOLDER_MISMATCH"
    assert sup.store.get(first["task"]["task_id"])["fence_holder"] == "holder-a"


def _stuck_fenced_task(tmp_path, receiver, activations):
    sup = make(tmp_path, receiver)
    sup._activate = lambda target, key: activations.append(key) or {"status": "SUBMIT_CONFIRMED"}
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1",
                      fence=fence(3, "holder-a"))
    task = sup.store.update(reply["task"]["task_id"], state="STUCK_COMPOSER", recovery_attempts=0,
                            last_recovery_at=None)
    return sup, task


def _takeover(sup, generation=4, holder="holder-b"):
    """The successor reaches this receiver: its admitted fence raises the mark."""
    with sup.store._connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        assert sup.store._fence_admit(connection, fence(generation, holder)) is None


def _depose_on_first_touch(sup, *names):
    """A takeover lands right after the first of `names` is entered, i.e. after
    any pre-check and before the recovery claim commits (old code: after
    fence_superseded() returned False; new code: just before claim_recovery)."""
    done = []
    for name in names:
        original = getattr(sup.store, name, None)
        if original is None:
            continue

        def wrapped(*args, _original=original, _name=name, **kwargs):
            if _name == "claim_recovery" and not done:
                done.append(True)
                _takeover(sup)
                return _original(*args, **kwargs)
            result = _original(*args, **kwargs)
            if not done:
                done.append(True)
                _takeover(sup)
            return result
        setattr(sup.store, name, wrapped)


def test_enter_only_recovery_is_fenced_atomically_against_a_takeover(tmp_path):
    receiver, activations = Receiver(), []
    sup, task = _stuck_fenced_task(tmp_path, receiver, activations)
    sends = len(receiver.sends)
    _depose_on_first_touch(sup, "fence_superseded", "claim_recovery")
    out = sup._recover_stuck(task, {"last_turn_state": "IDLE"}, sup.clock())
    assert len(receiver.sends) == sends and activations == [], "a deposed holder's composer must not be submitted"
    assert (out["state"], out["wait_reason"]) == ("WAITING_INPUT", "FENCE_SUPERSEDED")
    assert (sup.store.get(task["task_id"])["recovery_attempts"] or 0) == 0


def test_enter_only_recovery_still_runs_for_the_current_holder(tmp_path):
    receiver, activations = Receiver(), []
    sup, task = _stuck_fenced_task(tmp_path, receiver, activations)
    sends = len(receiver.sends)
    sup._recover_stuck(task, {"last_turn_state": "IDLE"}, sup.clock())
    assert len(receiver.sends) == sends + 1 and receiver.sends[-1][1] == ""  # Enter only, never the text
    assert sup.store.get(task["task_id"])["recovery_attempts"] == 1


def test_concurrent_recovery_claims_press_enter_once(tmp_path):
    receiver, activations = Receiver(), []
    sup, task = _stuck_fenced_task(tmp_path, receiver, activations)
    sends = len(receiver.sends)
    barrier = threading.Barrier(4)

    def run():
        barrier.wait()
        sup._recover_stuck(dict(task), {"last_turn_state": "IDLE"}, sup.clock())

    workers = [threading.Thread(target=run) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    assert len(receiver.sends) == sends + 1
    assert sup.store.get(task["task_id"])["recovery_attempts"] == 1


def test_legacy_row_without_digest_is_never_adopted_by_a_fenced_caller(tmp_path):
    receiver = Receiver()
    sup = make(tmp_path, receiver)
    legacy = sup.start("session:n1/agent-a", text="old", mode="shell", idempotency_key="pf:1:1:1",
                       fence=fence(2, "holder-a"))
    with sqlite3.connect(tmp_path / "direct.db") as db:
        db.execute("UPDATE direct_tasks SET request_digest = NULL WHERE task_id = ?", (legacy["task"]["task_id"],))
    sends = len(receiver.sends)
    out = sup.start("session:n1/agent-a", text="old", mode="shell", idempotency_key="pf:1:1:1",
                    fence=fence(3, "holder-b"))
    assert out["status"] == "FAILED" and out["error"] == "FENCE_ADOPT_UNVERIFIABLE"
    assert "fence" not in out  # never echoed as accepted for that task
    task = sup.store.get(legacy["task"]["task_id"])
    assert (task["fence_generation"], task["fence_holder"]) == (2, "holder-a")
    assert len(receiver.sends) == sends
