# -*- coding: utf8 -*-
"""
@project   Maprox <http://www.maprox.net>
@info      Balancer buffer limits tests (kernel/balancer.py)
@copyright 2009-2026, Maprox LLC

Runs without RabbitMQ: the AMQP threads and the broker object are stubbed,
so only the buffering logic is executed. Run from the repository root:

    python3 -m unittest tests_balancer

or as a part of the suite: python3 tests.py
"""

import time
import unittest
import unittest.mock

from collections import deque

import kernel.balancer as balancer
from kernel.config import conf


class FakeMessage:
    """Mimics the parts of kombu.Message the balancer uses."""

    def __init__(self):
        self.state = 'RECEIVED'

    def ack(self):
        self.state = 'ACKED'

    def requeue(self):
        if self.state != 'RECEIVED':
            raise RuntimeError('message state changed twice: ' + self.state)
        self.state = 'REQUEUED'


class FakeBroker:
    """Records what the balancer passed downstream, in order."""

    def __init__(self):
        self.sent = []

    def send(self, packets, routing_key=None, exchangeName=None):
        self.sent.extend(packets)


class BalancerBufferTestCase(unittest.TestCase):

    def setUp(self):
        # no AMQP threads, no real broker
        patcher = unittest.mock.patch.object(
            balancer.PacketReceiveManager, 'initReceiverThread',
            lambda self: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch.object(balancer, 'broker', FakeBroker())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = balancer.PacketReceiveManager()
        self.perUid = conf.balancerBufferLimitPerUid
        self.total = conf.balancerBufferLimitTotal

    def feed(self, uid, count, start = 0):
        """Pushes packets through the real consumer callback."""
        acked = requeued = 0
        for i in range(count):
            body = {'uid': uid, 'time': '2026.12.24T00:%02d:%02d' % (
                (start + i) // 60, (start + i) % 60)}
            message = FakeMessage()
            self.manager.threadReceiverOnMessage(body, message)
            if message.state == 'REQUEUED':
                requeued += 1
            elif message.state == 'ACKED':
                acked += 1
        return acked, requeued

    def buffered(self, uid):
        return len(self.manager._messages.get(uid, []))

    def test_hot_device_queue_does_not_grow(self):
        """The prod case: 33.5k packets of one device (OOMKill before)."""
        acked, requeued = self.feed('356917057458304', 33529)
        self.assertEqual(self.buffered('356917057458304'), self.perUid)
        self.assertEqual(self.manager._bufferedCount, self.perUid)
        self.assertEqual(acked, 0, 'overflow must not acknowledge packets')
        self.assertEqual(requeued, 33529 - self.perUid)

    def test_total_limit_wins_over_many_devices(self):
        """prefetch * devices may exceed the pod limit, the cap must not."""
        for i in range(50):
            self.feed('dev%03d' % i, self.perUid + 100)
        self.assertEqual(self.manager._bufferedCount, self.total)
        for i in range(50):
            self.assertLessEqual(self.buffered('dev%03d' % i), self.perUid)
        self.assertLessEqual(
            self.total, 4000,
            'total limit must keep the buffer below the 256Mi pod limit')

    def test_draining_frees_slots_and_acks(self):
        self.feed('dev1', self.perUid)
        first = self.manager._messages['dev1'][0]['message']
        sent = len(balancer.broker.sent)
        self.manager.messageReceived('dev1')
        self.assertEqual(self.manager._bufferedCount, self.perUid - 1)
        self.assertEqual(first.state, 'ACKED')
        self.assertEqual(len(balancer.broker.sent), sent + 1)
        acked, requeued = self.feed('dev1', 1, start=self.perUid)
        self.assertEqual((acked, requeued), (0, 0), 'slot was not reused')
        self.assertEqual(self.buffered('dev1'), self.perUid)

    def lockStale(self, uid):
        """Marks the device as waiting for a response since before the timeout"""
        self.manager._messagesLocks[uid] = (
            time.time() - balancer.QUEUE_MAX_TIMEOUT - 1)

    def test_unlock_by_timeout_sends_oldest_once(self):
        """
         A stale lock must release the OLDEST buffered packet, exactly once:
         the newer packet is not allowed to jump the queue, and the same one
         must not be handed downstream twice.
        """
        p2 = {'uid': 'dev1', 'time': '2026.12.24T00:00:02'}
        p3 = {'uid': 'dev1', 'time': '2026.12.24T00:00:03'}
        self.manager._messages['dev1'] = deque([
            {'message': FakeMessage(), 'body': p2},
            {'message': FakeMessage(), 'body': p3},
        ])
        self.manager._bufferedCount = 2
        self.lockStale('dev1')
        self.manager.sendMessage('dev1', p3)
        self.assertEqual(balancer.broker.sent, [p2])
        # the device is claimed again, so a second call sends nothing
        self.manager.sendMessage('dev1', p3)
        self.assertEqual(balancer.broker.sent, [p2], 'packet sent twice')
        # the response for the released packet moves the next one along
        self.manager.messageReceived('dev1')
        self.assertEqual(balancer.broker.sent, [p2, p3])
        self.assertEqual(self.buffered('dev1'), 1)
        self.assertEqual(self.manager._messages['dev1'][0]['body'], p3)
        # p3 waits for its own response, and is not sent a second time
        self.manager.messageReceived('dev1')
        self.assertEqual(balancer.broker.sent, [p2, p3], 'packet sent twice')
        self.assertNotIn('dev1', self.manager._messages)

    def test_unlock_by_timeout_on_empty_buffer(self):
        """
         Regression for the crash that cost a packet: the old code read
         self._messages[uid][0] here, so with no buffered packet it raised
         IndexError (KeyError for an unknown uid), the broad except caught it
         and acknowledged the packet that was being delivered right now.
        """
        p = {'uid': 'dev1', 'time': '2026.12.24T00:00:09'}
        self.manager._messages['dev1'] = deque()
        self.lockStale('dev1')
        self.manager.sendMessage('dev1', p)
        self.assertEqual(balancer.broker.sent, [p])
        self.assertEqual(self.manager._bufferedCount, 0)
        # an uid that was never seen must not explode either
        balancer.broker.sent = []
        unknown = {'uid': 'dev42', 'time': '2026.12.24T00:00:10'}
        self.lockStale('dev42')
        self.manager.sendMessage('dev42', unknown)
        self.assertEqual(balancer.broker.sent, [unknown])

    def test_empty_device_buffer_is_released(self):
        self.feed('dev1', 5)
        while self.buffered('dev1'):
            self.manager.messageReceived('dev1')
        self.assertNotIn('dev1', self.manager._messages)
        self.assertEqual(self.manager._bufferedCount, 0)
        self.manager.messageReceived('unknown-device')
        self.assertEqual(self.manager._bufferedCount, 0)

    def test_broken_packet_is_acked(self):
        """Old behaviour: a packet without 'time' is dropped, not buffered."""
        message = FakeMessage()
        self.manager.threadReceiverOnMessage({'uid': 'dev2'}, message)
        self.assertEqual(message.state, 'ACKED')
        self.assertEqual(self.manager._bufferedCount, 0)


if __name__ == '__main__':
    unittest.main()
