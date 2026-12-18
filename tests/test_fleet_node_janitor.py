"""Safety gates for the standalone node janitor; no tmux process touched."""
import importlib.util
import os
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

p=Path(__file__).resolve().parents[1]/'deploy/fleet-node-janitor.py'
spec=importlib.util.spec_from_file_location('fleet_node_janitor',p)
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class JanitorSafetyTest(unittest.TestCase):
    def test_protected_name(self):
        self.assertEqual(m.safe('tmcp-maint-hp-audit',True)[1],'protected')
        self.assertEqual(m.safe('my-manual-shell',True)[1],'protected')
    def test_attached_rejected(self):
        with patch.object(m,'details',return_value=['bash','1234','1','1','1']),patch.object(m,'unfinished',return_value=False):
            self.assertFalse(m.safe('hp-shell-old',True)[0])
    def test_unfinished_rejected(self):
        with patch.object(m,'details',return_value=['bash','1234','0','1','1']),patch.object(m,'unfinished',return_value=True):
            self.assertFalse(m.safe('hp-shell-old',True)[0])
    def test_live_child_rejected(self):
        with patch.object(m,'details',return_value=['bash','1234','0','1','1']),patch.object(m,'unfinished',return_value=False),patch.object(m,'cmd',return_value=(0,'python3')):
            self.assertEqual(m.safe('hp-shell-old',True)[1],'active-children')
    def test_unknown_agent_rejected(self):
        with patch.object(m,'details',return_value=['claude','1234','0','1','1']),patch.object(m,'unfinished',return_value=False):
            self.assertEqual(m.safe('hp-claude-old',True)[1],'agent-active-or-unknown')


class UnfinishedTargetTest(unittest.TestCase):
    """unfinished() must see every verbatim target form and fail closed."""

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)/"state"/"terminal-mcp"
        self.base.mkdir(parents=True)
        env={"XDG_STATE_HOME":str(Path(self.tmp.name)/"state")}
        self._env=patch.dict(os.environ,env)
        self._env.start();self.addCleanup(self._env.stop)
        self._saved={k:os.environ.pop(k,None) for k in
                     ("TERMINAL_MCP_QUEUE_DB","TERMINAL_MCP_BINDINGS_DB")}
        self.addCleanup(self._restore)
    def _restore(self):
        for k,v in self._saved.items():
            if v is not None:os.environ[k]=v
    def make_stores(self,direct=(),queue=(),bindings=()):
        c=sqlite3.connect(self.base/"direct_tasks.db")
        c.execute("CREATE TABLE direct_tasks (target TEXT,state TEXT,completed_at REAL)")
        c.executemany("INSERT INTO direct_tasks VALUES (?,?,?)",direct);c.commit();c.close()
        c=sqlite3.connect(self.base/"queue.db")
        c.execute("CREATE TABLE queue_tasks (session TEXT,status TEXT)")
        c.executemany("INSERT INTO queue_tasks VALUES (?,?)",queue);c.commit();c.close()
        c=sqlite3.connect(self.base/"bindings.db")
        c.execute("CREATE TABLE bindings (name TEXT,session TEXT)")
        c.executemany("INSERT INTO bindings VALUES (?,?)",bindings);c.commit();c.close()
    def test_qualified_direct_target_blocks(self):
        self.make_stores(direct=[("dell-linux/hp-shell-old","RUNNING",None)])
        self.assertTrue(m.unfinished("hp-shell-old"))
    def test_binding_and_prefixed_direct_targets_block(self):
        self.make_stores(
            direct=[("binding:primary","RUNNING",None),
                    ("session:hp-two-old","DISPATCH_UNCERTAIN",None),
                    ("secondary","WAITING_INPUT",None)],
            bindings=[("primary","hp-shell-old"),("secondary","hp-three-old")])
        self.assertTrue(m.unfinished("hp-shell-old"))
        self.assertTrue(m.unfinished("hp-two-old"))
        self.assertTrue(m.unfinished("hp-three-old"))  # bare binding alias
    def test_finished_and_other_session_do_not_block(self):
        self.make_stores(direct=[("dell-linux/hp-shell-old","DONE",123.0),
                                 ("dell-linux/hp-other-old","RUNNING",None)])
        self.assertFalse(m.unfinished("hp-shell-old"))
    def test_queue_tasks_block(self):
        self.make_stores(queue=[("hp-shell-old","QUEUED"),
                                ("dell-linux/hp-two-old","PAUSED"),
                                ("hp-three-old","COMPLETED"),
                                ("hp-four-old","FAILED")])
        self.assertTrue(m.unfinished("hp-shell-old"))
        self.assertTrue(m.unfinished("hp-two-old"))
        self.assertFalse(m.unfinished("hp-three-old"))
        self.assertFalse(m.unfinished("hp-four-old"))
    def test_all_stores_absent_is_legitimate(self):
        self.assertFalse(m.unfinished("hp-shell-old"))
    def test_partial_stores_fail_closed(self):
        c=sqlite3.connect(self.base/"direct_tasks.db")
        c.execute("CREATE TABLE direct_tasks (target TEXT,state TEXT,completed_at REAL)")
        c.commit();c.close()
        self.assertTrue(m.unfinished("hp-shell-old"))
    def test_corrupt_store_fails_closed(self):
        self.make_stores()
        (self.base/"queue.db").write_bytes(b"not a database")
        self.assertTrue(m.unfinished("hp-shell-old"))
    def test_override_to_missing_file_fails_closed(self):
        with patch.dict(os.environ,{"TERMINAL_MCP_QUEUE_DB":str(Path(self.tmp.name)/"nope.db")}):
            self.assertTrue(m.unfinished("hp-shell-old"))
    def test_safe_rejects_qualified_unfinished(self):
        self.make_stores(direct=[("dell-linux/hp-shell-old","RUNNING",None)])
        with patch.object(m,"details",return_value=["bash","1234","0","1","1"]):
            self.assertFalse(m.safe("hp-shell-old",True)[0])

if __name__=='__main__':unittest.main()
