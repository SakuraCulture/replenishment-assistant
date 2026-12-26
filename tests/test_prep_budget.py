"""Bounded resource claims including another process and abandoned reservations."""
from contextlib import ExitStack
from pathlib import Path
import json
import multiprocessing as mp
import os
import tempfile
import time
from unittest import TestCase
from unittest.mock import patch

from host_admission import Lease, MIB, pressure, reasons
from sqlite_identity import host_folder
from work_admission import shared

GIB = 1024*MIB


def sample(free=5632*MIB, commit=9*GIB):
    return dict(physical_available_bytes=free,commit_limit_bytes=16*GIB,commit_total_bytes=16*GIB-commit)


def peer(start, next_step):
    t=Lease('import')
    assert not t.reserve(3*GIB,sample)
    start.set()
    next_step.wait(30)
    os._exit(0)


class Budgets(TestCase):
    def setUp(self):
        stack=self.enterContext(ExitStack())
        folder=stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ,LOCALAPPDATA=folder))
        self.a=Lease('store')
        self.b=Lease('export')
        stack.callback(self.a.close)
        stack.callback(self.b.close)
        stack.enter_context(patch.object(shared,'congested_until',0))

    def test_overlap_hold_then_restore(self):
        self.assertEqual('',self.a.reserve(3*GIB,sample))
        self.assertIn('物理',self.b.reserve(3*GIB,sample))
        self.assertIn('物理',self.b.reserve(3*GIB,lambda:sample(4608*MIB)))
        self.assertEqual(3*GIB,self.b.sample['before'])
        self.assertEqual('',self.a.reserve(3*GIB,sample))
        self.a.close()
        self.assertIn('观察',self.b.reserve(3*GIB,sample))
        time.sleep(.63)
        self.assertEqual('',self.b.reserve(3*GIB,sample))

    def test_other_process_abandoned(self):
        ctx=mp.get_context('spawn')
        ready,exit_now=ctx.Event(),ctx.Event()
        child=ctx.Process(target=peer,args=(ready,exit_now))
        child.start()
        try:
            self.assertTrue(ready.wait(15))
            self.assertIn('物理',self.a.reserve(3*GIB,sample))
        finally:
            exit_now.set()
            child.join(15)
            self.assertEqual(0,child.exitcode)
        self.assertEqual('',self.b.reserve(3*GIB,sample))

    def test_independent_commit_and_missing(self):
        self.assertIn('提交余量',self.a.reserve(GIB,lambda:sample(commit=1300*MIB)))
        self.assertTrue(self.a.reserve(GIB,dict,speculative=True))
        self.assertEqual('',self.b.reserve(GIB,dict))
        self.assertTrue(self.a.reserve(GIB,dict))

    def test_queued_bytes(self):
        with shared.payload(179*MIB):
            self.assertIn('待写',self.a.reserve(GIB,sample))
        self.assertEqual('',self.a.reserve(GIB,sample))

    def test_peer_slow_commits_and_stable(self):
        root=host_folder()
        folder=root/'事务时序'
        folder.mkdir(parents=True)
        target=folder/'12345.jsonl'
        def append(start,sec):
            start_ns=int(start*1e9)
            with target.open('a') as out:
                print(json.dumps(dict(queue_ns=start_ns-2000,locked_ns=start_ns,
                    finished_ns=start_ns+sec*1e9,outcome='commit',changed=True,runtime='node')),file=out)
        now=time.time()
        for i in range(3):append(now-4+i,.36)
        self.assertTrue(pressure(root))
        self.assertTrue(self.a.reserve(512*MIB,sample))
        for i in range(3):append(now-.8+i*.2,.01)
        time.sleep(.15)
        self.assertFalse(pressure(root))
        self.assertEqual('',self.a.reserve(512*MIB,sample))
        self.assertTrue(reasons([(2,0,0)]))
        self.assertTrue(reasons([(0,1.5,0)]))
        self.assertFalse(reasons([(0,0,.36)]*2))
