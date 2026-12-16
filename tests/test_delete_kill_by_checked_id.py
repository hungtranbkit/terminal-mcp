"""Codex review of #167 ab109fb (P1): the scoped confirm step checked the
instance identity, then lifecycle.delete() looked the session up by NAME and
killed by name. A same-name replacement created in between could be killed.
The scoped path now kills the checked instance by tmux's "$N" id."""
from types import SimpleNamespace

from terminal_mcp.lifecycle import SessionLifecycleService


class _Tmux:
    def __init__(self, session_id, created_epoch=100, pane_pid=4242):
        self.session_id = session_id
        self.created_epoch = created_epoch
        self.pane_pid = pane_pid
        self.killed = []

    def get_session(self, name):
        return SimpleNamespace(name=name, session_id=self.session_id,
                               created_epoch=self.created_epoch, pane_pid=self.pane_pid)

    def kill_session(self, target):
        self.killed.append(target)


CHECKED = {"session_id": "$4", "created_epoch": 100, "pane_pid": 4242}


def _lifecycle(tmux):
    lc = SessionLifecycleService.__new__(SessionLifecycleService)
    lc.tmux = tmux
    return lc


def test_scoped_delete_refuses_a_replaced_instance_without_killing():
    tmux = _Tmux("$7")  # the checked instance was $4; a replacement now holds the name
    result = _lifecycle(tmux).delete("work-a", protected_sessions=(), expected_instance=CHECKED)
    assert result["error"] == "SESSION_GENERATION_CHANGED"
    assert tmux.killed == []


def test_scoped_delete_kills_the_checked_instance_by_id_not_name():
    tmux = _Tmux("$4")
    result = _lifecycle(tmux).delete("work-a", protected_sessions=(), expected_instance=CHECKED)
    assert result["deleted"] is True
    assert tmux.killed == ["$4"]


def test_unscoped_delete_is_unchanged_and_kills_by_name():
    tmux = _Tmux("$4")
    result = _lifecycle(tmux).delete("work-a", protected_sessions=())
    assert result["deleted"] is True
    assert tmux.killed == ["work-a"]


def test_scoped_delete_refuses_same_id_after_a_tmux_server_restart():
    """Codex R2: after a server restart a new same-name session can get the
    same $N; creation epoch / pane pid tell the instances apart."""
    tmux = _Tmux("$4", created_epoch=200, pane_pid=5151)
    result = _lifecycle(tmux).delete("work-a", protected_sessions=(), expected_instance=CHECKED)
    assert result["error"] == "SESSION_GENERATION_CHANGED"
    assert tmux.killed == []
