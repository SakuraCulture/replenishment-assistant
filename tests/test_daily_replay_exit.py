"""A stopped offline walk must not re-enter Qt or click the next control."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from daily_continuity_smoke import Walk


class ReplayExitTests(unittest.TestCase):
    def setUp(self):
        self.walk = Walk.__new__(Walk)
        self.walk.win = SimpleNamespace(closing=False)
        self.walk.result = {'passed': False}
        self.walk.waits = []
        self.walk.log = Mock()
        self.walk.modal_error = None
        self.walk.stage = '定时补货'

    @patch('application_runtime.ui_allowed', return_value=True)
    def test_pending_close_blocks_control_and_reader(self, _):
        self.walk.win.closing = True
        read = Mock()
        control = Mock()
        with self.assertRaises(InterruptedError):
            self.walk.wait(read, '检查回执')
        with self.assertRaises(InterruptedError):
            self.walk.press(control)
        read.assert_not_called()
        control.text.assert_not_called()
        self.assertTrue(self.walk.result['interrupted'])
        self.assertFalse(self.walk.result['passed'])
        self.assertEqual([w['what'] for w in self.walk.waits], ['检查回执'])

    @patch('application_runtime.ui_allowed', return_value=False)
    @patch('daily_continuity_smoke.QEventLoop')
    def test_event_loop_exit_skips_next_timer(self, loop, _):
        with self.assertRaises(InterruptedError):
            self.walk.pump()
        loop.assert_not_called()

    @patch('application_runtime.ui_allowed', side_effect=[True, False])
    @patch('daily_continuity_smoke.QTimer')
    @patch('daily_continuity_smoke.QEventLoop')
    def test_close_while_waiting_never_returns_a_success(self, loop, timer, _):
        with self.assertRaises(InterruptedError):
            self.walk.pump()
        timer.singleShot.assert_called_once()
        loop.return_value.exec.assert_called_once()
        self.assertTrue(self.walk.result['interrupted'])

    @patch('application_runtime.ui_allowed', return_value=True)
    def test_running_walk_still_reads_ready_result(self, _):
        self.assertEqual(self.walk.wait(lambda: 9, '签发状态'), 9)
        self.assertNotIn('interrupted', self.walk.result)
