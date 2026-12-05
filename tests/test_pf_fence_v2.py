"""pf-fence-v2 (#172 review F3/F4): the fence carries the PF lease's not_after.

F3: v1's high-water mark is "newest generation seen HERE", not "lease still
held". v2 refuses an expired fence at admit, and refuses every claim
(dispatch/continuation and Enter-only recovery) that would not leave
skew + one bounded send before not_after. That does not depend on the
successor having reached this receiver.

F4: the claim is not the write. The send carries deadline = not_after - skew,
checked in the supervisor and again right before the first pane write (core,
local or on a node via the new /send-pinned-deadline endpoint; an old node
404s -> PINNED_DEADLINE_UNSUPPORTED, nothing sent).

Clock skew, late send and restart are covered. Disposable stores only; the
node-agent tests use the suite's private tmux socket.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time

import pytest
from starlette.testclient import TestClient

from terminal_mcp.core import TerminalService
from terminal_mcp.direct_task import DirectTaskStore
from terminal_mcp.grants import SessionGrantStore
from terminal_mcp.node_agent import build_node_agent
from terminal_mcp.node_client import NodeClientError, RemoteNodeClient
from tests.conftest import tmux_cmd
from tests.test_node_agent import TOKEN, _auth, _config
from tests.test_pf_fence_v1 import AUTH, INSTANCE, PF_SERVICE, Clock, Receiver, Sup, rows

SKEW, BUDGET = 5.0, 25.0


class DeadlineReceiver(Receiver):
    """Records the deadline each pinned send carried; refuses after it like core does."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.deadlines = []

    def pinned_send(self, target, text, key, instance, deadline=None):
        self.deadlines.append(deadline)
        if deadline is not None and self.clock() >= deadline:
            return {"status": "BLOCKED", "error": "SEND_DEADLINE_PASSED", "evidence": {"delivery_state": "BLOCKED"}}
        return super().pinned_send(target, text, key, instance)


def v2(tmp_path, clock=None, *, v2_on=True, db="direct.db", receiver=None):
    clock = clock or Clock()
    receiver = receiver or DeadlineReceiver(clock)
    sup = Sup(DirectTaskStore(tmp_path / db), send=lambda *a: pytest.fail("unpinned send"),
              pinned_send=receiver.pinned_send, require_instance=True, fence_enabled=True,
              fence_authorities={AUTH: frozenset({PF_SERVICE})}, fence_v2=v2_on,
              fence_skew_seconds=SKEW, fence_send_budget_seconds=BUDGET,
              status=receiver.status, tail=receiver.tail, clock=clock, settle_seconds=1)
    return sup, receiver, clock


def f(generation, not_after, holder="holder-a"):
    return {"authority": AUTH, "generation": generation, "holder": holder, "not_after": not_after}


def marks(tmp_path):
    with sqlite3.connect(tmp_path / "direct.db") as db:
        return db.execute("SELECT generation, holder FROM direct_task_fences").fetchall()


# -- contract surface ---------------------------------------------------------

def test_v2_is_advertised_only_with_v1_and_v2_flags(tmp_path):
    assert v2(tmp_path)[0].capabilities() == ["session-pin-v1", "pf-fence-v1", "pf-fence-v2"]
    assert v2(tmp_path, v2_on=False, db="b.db")[0].capabilities() == ["session-pin-v1", "pf-fence-v1"]


def test_v1_receiver_keeps_the_exact_v1_shape(tmp_path):
    sup, rx, clock = v2(tmp_path, v2_on=False)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(1, clock() + 60))
    assert out == {"status": "FAILED", "error": "INVALID_FENCE"} and rows(tmp_path) == []


def test_v2_receiver_refuses_an_untimed_fence_before_persist(tmp_path):
    sup, rx, clock = v2(tmp_path)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                    fence={"authority": AUTH, "generation": 1, "holder": "holder-a"})
    assert out == {"status": "FAILED", "error": "FENCE_NOT_AFTER_REQUIRED"}
    assert rows(tmp_path) == [] and marks(tmp_path) == [] and rx.sends == []


@pytest.mark.parametrize("bad", [True, "123", float("nan"), float("inf"), -1, 0])
def test_malformed_not_after_is_invalid(tmp_path, bad):
    sup, rx, clock = v2(tmp_path)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1", fence=f(1, bad))
    assert out["error"] == "INVALID_FENCE" and rows(tmp_path) == []


def test_not_after_far_in_the_future_is_invalid(tmp_path):
    sup, rx, clock = v2(tmp_path)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(1, clock() + 10 * 3600))
    assert out["error"] == "INVALID_FENCE" and marks(tmp_path) == []


# -- F3: lease expiry, independent of the successor reaching this receiver -----

def test_expired_fence_is_refused_at_admit_without_touching_the_mark(tmp_path):
    sup, rx, clock = v2(tmp_path)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(7, clock() + SKEW + BUDGET))
    assert out["error"] == "FENCE_EXPIRED" and rows(tmp_path) == [] and marks(tmp_path) == [] and rx.sends == []


@pytest.mark.parametrize("receiver_offset,admitted", [
    (-4.0, True),    # receiver clock 4 s behind PF
    (+0.0, True),
    (+29.9, True),   # 60 - 29.9 = 30.1 s left > skew + send budget (30)
    (+30.0, False),  # exactly skew + budget: refused (no room for one bounded send)
    (+58.0, False),  # receiver clock ahead of PF: refused although PF still thinks it is valid
])
def test_clock_skew_margin_at_admit(tmp_path, receiver_offset, admitted):
    pf_now = 2_000_000.0
    clock = Clock()
    clock.now = pf_now + receiver_offset
    sup, rx, _ = v2(tmp_path, clock)
    out = sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(1, pf_now + 60))
    assert ("fence" in out and out.get("status") != "FAILED") is admitted, out
    assert (len(rx.sends) == 1) is admitted


def test_deposed_holder_is_refused_even_before_the_successor_reaches_this_receiver(tmp_path):
    """Review repro test_gap_deposed_holder_... : with v2 the gap is closed by time, not by the mark."""
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    sup.start("session:n1/agent-a", text="a1", mode="shell", idempotency_key="pf:1:1:1", fence=f(1, t0 + 60))
    clock.now = t0 + 60  # holder-a's lease ended; the successor has not called this receiver yet
    late = sup.start("session:n1/agent-b", text="a2 (deposed)", mode="shell", idempotency_key="pf:2:1:1",
                     fence=f(1, t0 + 60))
    assert late["error"] == "FENCE_EXPIRED"
    assert [s[1] for s in rx.sends] == ["a1"]


def test_continuation_claim_needs_lease_time_left_and_parks_typed(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    first = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    task_id = first["task"]["task_id"]
    assert [s[1] for s in rx.sends] == ["one"]
    clock.now = t0 + 60 - SKEW - BUDGET  # at the floor: no room for one more bounded send
    for _ in range(4):
        clock.now += 1
        sup.tick()
    task = sup.store.get(task_id)
    assert [s[1] for s in rx.sends] == ["one"], "no continuation after the lease bound"
    assert task["wait_reason"] == "FENCE_EXPIRED" and task["state"] != "DONE"
    view = sup.get(task_id, refresh=False)["task"]["fence"]
    assert view["expired"] is True and view["not_after"] == t0 + 60


def test_renew_same_key_extends_not_after_without_sending_and_resumes_once(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    first = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    task_id = first["task"]["task_id"]
    for _ in range(4):
        clock.now += 10 if clock.now < t0 + 31 else 1
        sup.tick()
    assert sup.store.get(task_id)["wait_reason"] == "FENCE_EXPIRED"
    assert [s[1] for s in rx.sends] == ["one"]
    renew = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 220))
    assert renew["deduplicated"] is True and renew["fence"] == {"authority": AUTH, "accepted": 1}
    assert sup.store.get(task_id)["fence_not_after"] == t0 + 220
    assert [s[1] for s in rx.sends] == ["one"], "renewing never sends"
    # A stale/out-of-order renew with an earlier bound never lowers it.
    sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
              fence=f(1, t0 + 100))
    assert sup.store.get(task_id)["fence_not_after"] == t0 + 220
    for _ in range(4):
        clock.now += 1
        sup.tick()
    assert [s[1] for s in rx.sends] == ["one", "two"]


def test_successor_adopts_an_expired_task_with_its_own_bound(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    first = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    clock.now = t0 + 100  # holder-a expired; D1 minted generation 2 after expires_at + grace
    sup.tick()
    adopted = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                        fence=f(2, t0 + 280, "holder-b"))
    assert adopted["fence"]["accepted"] == 2
    task = sup.store.get(first["task"]["task_id"])
    assert (task["fence_generation"], task["fence_holder"], task["fence_not_after"]) == (2, "holder-b", t0 + 280)
    for _ in range(4):
        clock.now += 1
        sup.tick()
    assert [s[1] for s in rx.sends] == ["one", "two"]


def test_recovery_enter_is_refused_after_the_lease_bound(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    sup._activate = lambda *a: pytest.fail("activate must not be used for a timed fence")
    task = sup.store.update(reply["task"]["task_id"], state="STUCK_COMPOSER", recovery_attempts=0,
                            last_recovery_at=None)
    clock.now = t0 + 31  # inside skew + budget of not_after
    sends = len(rx.sends)
    out = sup._recover_stuck(task, {"last_turn_state": "IDLE"}, clock())
    assert len(rx.sends) == sends and out["wait_reason"] == "FENCE_EXPIRED"
    assert (sup.store.get(task["task_id"])["recovery_attempts"] or 0) == 0


def test_recovery_enter_runs_with_a_deadline_while_the_lease_is_valid(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    reply = sup.start("session:n1/agent-a", text="go", mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    sup._activate = lambda *a: pytest.fail("activate must not be used for a timed fence")
    task = sup.store.update(reply["task"]["task_id"], state="STUCK_COMPOSER", recovery_attempts=0,
                            last_recovery_at=None)
    sup._recover_stuck(task, {"last_turn_state": "IDLE"}, clock())
    assert rx.sends[-1][1] == "" and rx.deadlines[-1] == t0 + 60 - SKEW


# -- F4: late send ---------------------------------------------------------------

def test_every_timed_send_carries_deadline_not_after_minus_skew(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    sup.start("session:n1/agent-a", text="a", mode="shell", idempotency_key="pf:1:1:1", fence=f(1, t0 + 60))
    assert rx.deadlines == [t0 + 60 - SKEW]


def test_deadline_passing_between_claim_and_send_types_nothing(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    original = sup.store.claim_dispatch

    def slow_claim(*args, **kwargs):
        claimed = original(*args, **kwargs)
        clock.now = t0 + 60 - SKEW  # the process stalled after the claim (GC, swap, network)
        return claimed

    sup.store.claim_dispatch = slow_claim
    out = sup.start("session:n1/agent-a", text="late", mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(1, t0 + 60))
    task = sup.store.get(out["task"]["task_id"])
    assert rx.sends == []
    assert task["receipt"] == "NOT_SENT" and "SEND_DEADLINE_PASSED" in (task["reason"] or "")
    assert task["dispatches"] == 0


# -- restart ---------------------------------------------------------------------

def test_not_after_is_durable_across_a_receiver_restart(tmp_path):
    sup, rx, clock = v2(tmp_path)
    t0 = clock()
    first = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                      fence=f(1, t0 + 60))
    clock.now = t0 + 31
    restarted, _, _ = v2(tmp_path, clock, receiver=rx)  # new store handle + supervisor on the same file
    for _ in range(4):
        clock.now += 1
        restarted.tick()
    assert [s[1] for s in rx.sends] == ["one"]
    assert restarted.store.get(first["task"]["task_id"])["wait_reason"] == "FENCE_EXPIRED"
    late = restarted.start("session:n1/agent-b", text="x", mode="shell", idempotency_key="pf:2:1:1",
                           fence=f(1, t0 + 50))
    assert late["error"] == "FENCE_EXPIRED"


def test_legacy_v1_task_rows_are_unaffected_by_the_time_predicate(tmp_path):
    """A row admitted under v1 (no not_after) keeps v1 behaviour after the v2 flag is turned on."""
    sup1, rx1, clock = v2(tmp_path, v2_on=False)
    sup1.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
               fence={"authority": AUTH, "generation": 1, "holder": "holder-a"})
    sup2, _, _ = v2(tmp_path, clock, receiver=rx1)
    for _ in range(4):
        clock.now += 1
        sup2.tick()
    assert [s[1] for s in rx1.sends] == ["one", "two"]


# -- core / node: the deadline at the pane write ----------------------------------

@pytest.fixture
def agent(tmp_path):
    terminal = TerminalService(_config(tmp_path), grants=SessionGrantStore(tmp_path / "grants.db"))
    client = TestClient(build_node_agent(node_id="test-node", terminal=terminal, token=TOKEN,
                                         workspace_root=str(tmp_path)))
    client.terminal = terminal
    client.created = []
    yield client
    for name in client.created:
        subprocess.run([*tmux_cmd(), "kill-session", "-t", name], check=False, capture_output=True)


def _session(client, name):
    assert client.post("/v1/sessions", headers=_auth(), json={"name": name, "agent_type": "shell"}).status_code == 200
    client.created.append(name)
    return client.get(f"/v1/sessions/{name}/status", headers=_auth()).json()["session_instance"]


def _screen(client, name):
    return "\n".join(client.terminal.tmux.capture_lines(name, 40))


def test_node_refuses_a_send_whose_deadline_passed_before_the_first_write(agent):
    instance = _session(agent, "agent-v2-late")
    reply = agent.post("/v1/sessions/agent-v2-late/send-pinned-deadline", headers=_auth(), json={
        "expected_instance": instance, "text": "printf LATE_SEND_VIOLATION", "press_enter": True,
        "idempotency_key": "v2-late", "send_deadline": time.time() - 0.001}).json()
    assert reply["error"] == "SEND_DEADLINE_PASSED"
    assert reply["sent"] is False and reply["enter_sent"] is False and reply["delivery_state"] == "BLOCKED"
    time.sleep(0.3)
    assert "LATE_SEND_VIOLATION" not in _screen(agent, "agent-v2-late")


def test_node_sends_before_the_deadline(agent):
    instance = _session(agent, "agent-v2-ok")
    reply = agent.post("/v1/sessions/agent-v2-ok/send-pinned-deadline", headers=_auth(), json={
        "expected_instance": instance, "text": "printf V2_OK_MARK", "press_enter": True,
        "idempotency_key": "v2-ok", "send_deadline": time.time() + 30}).json()
    assert reply.get("sent") is True, reply
    time.sleep(0.5)
    assert "V2_OK_MARK" in _screen(agent, "agent-v2-ok")


@pytest.mark.parametrize("deadline", [None, True, "soon", float("nan")])
def test_node_rejects_a_missing_or_malformed_deadline_and_types_nothing(agent, deadline):
    instance = _session(agent, "agent-v2-bad")
    body = {"expected_instance": instance, "text": "printf BAD_DEADLINE_VIOLATION", "press_enter": True,
            "idempotency_key": f"v2-bad-{deadline!r}"}
    if deadline is not None:
        body["send_deadline"] = deadline
    reply = agent.post("/v1/sessions/agent-v2-bad/send-pinned-deadline",
                       headers={**_auth(), "content-type": "application/json"},
                       content=json.dumps(body, allow_nan=True))
    assert reply.status_code == 400 and reply.json()["error"] in {"INVALID_SEND_DEADLINE"}
    time.sleep(0.3)
    assert "BAD_DEADLINE_VIOLATION" not in _screen(agent, "agent-v2-bad")


def test_old_node_without_the_deadline_endpoint_fails_closed():
    calls = []

    class OldNode(RemoteNodeClient):
        def __init__(self):
            pass

        def _request(self, method, path, body=None, params=None, **kwargs):
            calls.append(path)
            raise NodeClientError("not found", http_status=404)

    out = OldNode().send_text("agent-a", "x", True, expected_instance=INSTANCE, idempotency_key="k",
                              send_deadline=time.time() + 30)
    assert out == {"error": "PINNED_DEADLINE_UNSUPPORTED", "sent": False, "enter_sent": False,
                   "delivery_state": "BLOCKED"}
    assert calls == ["/v1/sessions/agent-a/send-pinned-deadline"], "never falls back to /send-pinned"


def test_a_deadline_without_a_pin_is_refused_not_dropped():
    class Node(RemoteNodeClient):
        def __init__(self):
            pass

        def _request(self, *a, **k):
            pytest.fail("no request")

    out = Node().send_text("agent-a", "x", True, idempotency_key="k", send_deadline=time.time() + 30)
    assert out["error"] == "SEND_DEADLINE_REQUIRES_PIN" and out["sent"] is False


# -- Codex review of #173 at 6f2e3e8 (P1): v1 dedup must not erase a timed bound --

def _bound(tmp_path):
    with sqlite3.connect(tmp_path / "direct.db") as db:
        return db.execute("SELECT fence_generation, fence_not_after FROM direct_tasks").fetchall()


def test_same_generation_untimed_v1_dedup_keeps_the_timed_bound(tmp_path):
    """Rollback / mixed versions: v2 OFF, the same holder re-sends the same key
    without not_after. The persisted bound must survive, so turning v2 back on
    cannot dispatch the task past the original lease."""
    sup, rx, clock = v2(tmp_path)
    bound = clock() + 120
    out = sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                    fence=f(1, bound))
    assert out.get("error") is None, out
    v1_sup, _, _ = v2(tmp_path, clock, v2_on=False, receiver=rx)
    again = v1_sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
                         fence={"authority": AUTH, "generation": 1, "holder": "holder-a"})
    assert again.get("error") is None, again
    assert _bound(tmp_path) == [(1, bound)]


def test_same_generation_timed_renew_still_raises_and_never_lowers(tmp_path):
    sup, rx, clock = v2(tmp_path)
    bound = clock() + 120
    sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
              fence=f(1, bound))
    sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
              fence=f(1, bound - 60))
    assert _bound(tmp_path) == [(1, bound)]
    sup.start("session:n1/agent-a", steps=["one", "two"], mode="shell", idempotency_key="pf:1:1:1",
              fence=f(1, bound + 60))
    assert _bound(tmp_path) == [(1, bound + 60)]
