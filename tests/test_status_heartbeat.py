import unittest
from unittest.mock import Mock, call

from clients.status_heartbeat import OFFLINE, Reporter


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.send = Mock(return_value=True)
        self.reporter = Reporter(self.send)
        self.current = Mock(return_value=(0, '编辑器'))

    def test_active_for_an_hour_in_one_application(self):
        for t in range(0, 3601, 5):
            self.reporter.poll(t, 1, self.current)
        self.assertEqual(self.send.call_args_list, [call(0, '编辑器')] * 31)

    def test_idle_once_then_resume_same_application(self):
        for t in (0, 599, 600, 605, 1200):
            self.reporter.poll(t, t, self.current)
        self.assertEqual(self.current.call_count, 2)
        self.reporter.poll(1205, 0, self.current)
        self.assertEqual(self.send.call_args_list, [
            call(0, '编辑器'), call(0, '编辑器'), call(*OFFLINE), call(0, '编辑器')])

    def test_changes_and_failed_requests(self):
        self.send.side_effect = [False, True, True]
        for t in (0, 5, 10):
            self.reporter.poll(t, 0, self.current)
        self.current.return_value = (1, '锁屏')
        self.reporter.poll(15, 0, self.current)
        self.assertEqual(self.send.call_args_list, [
            call(0, '编辑器'), call(0, '编辑器'), call(1, '锁屏')])

    def test_unknown_activity_never_extends_an_online_report(self):
        self.reporter.poll(0, 0, self.current)
        self.reporter.poll(700, None, self.current)
        self.reporter.poll(705, 1, self.current)
        self.assertEqual(self.send.call_count, 2)
