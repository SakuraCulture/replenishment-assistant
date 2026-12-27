"""A one-lane daily calculation must leave the GUI interpreter free."""
from collections import deque
from concurrent.futures import Future
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import manual_reads
import scheduled_reads


class SingleLane(TestCase):
    def mode(self, slots, switch, journal=True, catalog=True):
        raw = manual_reads.Source(Path('frozen'), 'A', 'a.xlsx', {},
                                  {'report': {'rows': 15000}}, {}, {}, [1875, 375])
        part = SimpleNamespace(parts={'A': (raw, 1875)})
        loaded = {'normalized': part, 'intake': {'catalogs': {'仓': {}} if catalog else None}}
        owner = SimpleNamespace(encoded={}) if journal else None
        with patch.object(manual_reads, 'common', return_value={}), \
             patch.object(manual_reads, 'enabled', return_value=switch):
            return manual_reads.Inputs(loaded, {'A': None}, Event(), Mock(), slots, owner).dispatch_mode

    def test_switch_controls_approved_manual_input(self):
        self.assertEqual(self.mode(1, True), 'single')
        self.assertEqual(self.mode(1, False), 'original')
        self.assertEqual(self.mode(1, True, False), 'original')
        self.assertEqual(self.mode(1, True, catalog=False), 'original')
        for lanes in (2, 4):
            self.assertEqual(self.mode(lanes, True), 'dual')
            self.assertEqual(self.mode(lanes, False), 'original')

    def window(self, capacity=True):
        source = Mock(dispatch_mode='single')
        source.valid.return_value = True
        source.prepare_bytes.return_value = 128
        source.description.side_effect = lambda code: 'frozen-' + code
        executor = Mock()
        future = Future()
        future.set_result(('contents', (9, 10, 11, 12, 2)))
        executor.submit.return_value = future
        budget = Mock()
        budget.allow_read.return_value = capacity
        return scheduled_reads.Window(source, executor, Event(), 1, budget)

    def test_one_worker_does_not_prepare_the_next_store(self):
        with self.window() as window:
            jobs = deque([('A', {}), ('B', {})])
            window.prepare(jobs, {}, lambda: None)
            window.executor.submit.assert_called_once_with(scheduled_reads.prepare, 'frozen-A')
            window.capacity.allow_read.assert_called_once_with('A', 'A')
            window.inputs.assert_called_once_with('A', grouped='contents')
            self.assertFalse(window.futures)
            self.assertEqual([t[0] for t in jobs], ['A', 'B'])

    def test_unknown_resource_preserves_inline_handling(self):
        with self.window(False) as window:
            window.prepare([('A', {})], {}, lambda: None)
            window.executor.submit.assert_not_called()
            window.inputs.assert_called_once_with('A')

    def test_cancellation_does_not_dispatch(self):
        from runtime_support import Cancelled
        with self.window() as window:
            window.inputs.valid.return_value = False
            with self.assertRaises(Cancelled):
                window.prepare([('A', {}), ('B', {})], {}, lambda: None)
            window.executor.submit.assert_not_called()
            window.inputs.assert_not_called()
