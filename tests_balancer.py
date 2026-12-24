# -*- coding: utf8 -*-
"""
@project   Maprox <http://www.maprox.net>
@info      Balancer buffer and in-flight tests (kernel/balancer.py)
@copyright 2009-2026, Maprox LLC

Runs without RabbitMQ: the AMQP threads and the broker object are stubbed,
so only the buffering logic is executed. Run from the repository root:

    python3 -m unittest tests_balancer

or as a part of the suite: python3 tests.py

Every case is written without threads: the two threads that share the buffer
(ReceiverThread and SignalResponseThread) are called one after another, in the
order that produced the duplicated packets in production.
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

    def timeAt(self, offset):
        """Packet time of the offset-th packet of a device, as feed makes it"""
        return '2026.12.24T00:%02d:%02d' % (offset // 60, offset % 60)

    def feed(self, uid, count, start = 0):
        """Pushes packets through the real consumer callback."""
        acked = requeued = 0
        for i in range(count):
            body = {'uid': uid, 'time': self.timeAt(start + i)}
            message = FakeMessage()
            self.manager.threadReceiverOnMessage(body, message)
            if message.state == 'REQUEUED':
                requeued += 1
            elif message.state == 'ACKED':
                acked += 1
        return acked, requeued

    def buffered(self, uid):
        """Packets of a device that wait in the buffer, nothing in flight"""
        return len(self.manager._messages.get(uid, []))

    def tracked(self, uid):
        """Waiting plus the one in flight: all memory held for a device"""
        return self.buffered(uid) + (1 if uid in self.manager._inFlight else 0)

    def sentTimes(self):
        return [packet['time'] for packet in balancer.broker.sent]

    def inFlightTime(self, uid):
        slot = self.manager._inFlight.get(uid)
        return None if slot is None else slot['body']['time']

    def lockStale(self, uid):
        """Marks the device as waiting for a response since before the timeout"""
        self.manager._messagesLocks[uid] = (
            time.time() - balancer.QUEUE_MAX_TIMEOUT - 1)

    # ---------------------------------------------------------- the memory cap

    def test_hot_device_queue_does_not_grow(self):
        """The prod case: 33.5k packets of one device (OOMKill before)."""
        acked, requeued = self.feed('356917057458304', 33529)
        self.assertEqual(self.tracked('356917057458304'), self.perUid)
        self.assertEqual(self.buffered('356917057458304'), self.perUid - 1,
            'one packet of the device is in flight, the rest waits')
        self.assertEqual(self.manager._bufferedCount, self.perUid)
        self.assertEqual(acked, 0, 'overflow must not acknowledge packets')
        self.assertEqual(requeued, 33529 - self.perUid)

    def test_total_limit_wins_over_many_devices(self):
        """prefetch * devices may exceed the pod limit, the cap must not."""
        for i in range(50):
            self.feed('dev%03d' % i, self.perUid + 100)
        self.assertEqual(self.manager._bufferedCount, self.total)
        for i in range(50):
            self.assertLessEqual(self.tracked('dev%03d' % i), self.perUid)
        self.assertLessEqual(
            self.total, 4000,
            'total limit must keep the buffer below the 256Mi pod limit')

    def test_draining_frees_slots_and_acks(self):
        self.feed('dev1', self.perUid)
        inFlight = self.manager._inFlight['dev1']
        sent = len(balancer.broker.sent)
        self.manager.messageReceived('dev1')
        self.assertEqual(self.manager._bufferedCount, self.perUid - 1)
        self.assertEqual(inFlight['message'].state, 'ACKED')
        self.assertEqual(len(balancer.broker.sent), sent + 1)
        # the packet that was handed downstream is the one now in flight
        self.assertEqual(balancer.broker.sent[-1],
            self.manager._inFlight['dev1']['body'])
        acked, requeued = self.feed('dev1', 1, start=self.perUid)
        self.assertEqual((acked, requeued), (0, 0), 'slot was not reused')
        self.assertEqual(self.tracked('dev1'), self.perUid)

    def test_empty_device_buffer_is_released(self):
        self.feed('dev1', 5)
        while self.tracked('dev1'):
            self.manager.messageReceived('dev1')
        self.assertNotIn('dev1', self.manager._messages)
        self.assertNotIn('dev1', self.manager._inFlight)
        self.assertNotIn('dev1', self.manager._messagesLocks)
        self.assertEqual(self.manager._bufferedCount, 0)
        self.manager.messageReceived('unknown-device')
        self.assertEqual(self.manager._bufferedCount, 0)

    def test_broken_packet_is_acked(self):
        """Old behaviour: a packet without 'time' is dropped, not buffered."""
        message = FakeMessage()
        self.manager.threadReceiverOnMessage({'uid': 'dev2'}, message)
        self.assertEqual(message.state, 'ACKED')
        self.assertEqual(self.manager._bufferedCount, 0)

    # ------------------------------------------------- one packet in flight

    def test_packet_in_flight_leaves_the_buffer(self):
        """
         The invariant that was missing in prod: while a packet is on the way
         downstream it must not sit at the head of the buffer as well. It did,
         so a timed out lock sent it again and the answer to it sent it a third
         time on its way out - 4753 copies of the packet of 2026.12.03.
        """
        self.feed('dev1', 3)
        self.assertEqual(self.sentTimes(), [self.timeAt(0)],
            'the device had one packet on the way')
        self.assertEqual(self.inFlightTime('dev1'), self.timeAt(0))
        self.assertEqual(
            [e['body']['time'] for e in self.manager._messages['dev1']],
            [self.timeAt(1), self.timeAt(2)],
            'the in flight packet was still in the buffer')
        # the in flight packet counts against the memory of the device
        self.assertEqual(self.manager._bufferedCount, 3)

    def test_fifo_kept_while_device_busy(self):
        """Buffered packets go downstream oldest first, one at a time."""
        self.feed('dev1', 5)
        for i in range(5):
            self.manager.messageReceived('dev1')
        self.assertEqual(self.sentTimes(),
            [self.timeAt(i) for i in range(5)])
        self.assertNotIn('dev1', self.manager._messages)
        self.assertEqual(self.manager._bufferedCount, 0)

    def test_unlock_by_timeout_repeats_the_packet_in_flight(self):
        """
         A stale lock means the answer to the packet that is ALREADY on the way
         is missing, so that packet is the one to try again. Repeating it is
         allowed (at-least-once), taking anything else out of the buffer
         is not: the newer packet must not jump the queue, and the ones that
         wait must stay in the buffer.
        """
        self.feed('dev1', 3)             # p1 in flight, p2 and p3 waiting
        p3 = {'uid': 'dev1', 'time': self.timeAt(2)}
        self.lockStale('dev1')
        self.manager.sendMessage('dev1', p3)
        self.assertEqual(self.sentTimes(), [self.timeAt(0), self.timeAt(0)])
        self.assertEqual(self.buffered('dev1'), 2, 'a retry took a packet')
        self.assertEqual(self.inFlightTime('dev1'), self.timeAt(0))
        # the device is claimed again by the retry, so a second call within the
        # timeout window sends nothing
        self.manager.sendMessage('dev1', p3)
        self.assertEqual(self.sentTimes(), [self.timeAt(0), self.timeAt(0)])
        # another timeout: the same packet again, the buffer still intact
        self.lockStale('dev1')
        self.manager.sendMessage('dev1', p3)
        self.assertEqual(self.sentTimes(), [self.timeAt(0)] * 3)
        self.assertEqual(self.buffered('dev1'), 2, 'a retry drained it')
        # the (late) answer for p1 moves the queue by exactly one packet
        self.manager.messageReceived('dev1')
        self.assertEqual(self.sentTimes(),
            [self.timeAt(0)] * 3 + [self.timeAt(1)])
        self.assertEqual(self.inFlightTime('dev1'), self.timeAt(1))
        self.assertEqual(self.buffered('dev1'), 1)
        # p3 waits for its own answer and is not sent twice
        self.manager.messageReceived('dev1')
        self.assertEqual(self.sentTimes(),
            [self.timeAt(0)] * 3 + [self.timeAt(1), self.timeAt(2)])
        self.manager.messageReceived('dev1')
        self.assertEqual(self.manager._bufferedCount, 0)
        self.assertNotIn('dev1', self.manager._messages)

    def test_answer_moves_the_queue_once_per_packet(self):
        """
         The retry above leaves a second answer behind. An answer is only ever
         an answer for the packet in flight, so extra ones must not walk the
         buffer: that is how one duplicated packet turned into a shifted queue
         and thousands of rows.
        """
        self.feed('dev1', 3)              # p1 in flight, p2 and p3 waiting
        first = self.manager._inFlight['dev1']['message']
        self.manager.messageReceived('dev1', self.timeAt(0))
        self.assertEqual(self.sentTimes(), [self.timeAt(0), self.timeAt(1)])
        self.assertEqual(first.state, 'ACKED')
        # the answer of the repeated p1 arrives late: p2 is in flight now, and
        # p2 stays in flight - the buffer does not move
        self.manager.messageReceived('dev1', self.timeAt(0))
        self.assertEqual(self.sentTimes(), [self.timeAt(0), self.timeAt(1)])
        self.assertEqual(self.inFlightTime('dev1'), self.timeAt(1))
        self.assertEqual(self.buffered('dev1'), 1)
        self.assertEqual(self.manager._bufferedCount, 2)
        # p2's own answer moves it along
        self.manager.messageReceived('dev1', self.timeAt(1))
        self.assertEqual(self.sentTimes(),
            [self.timeAt(0), self.timeAt(1), self.timeAt(2)])
        self.assertEqual(self.buffered('dev1'), 0)

    def test_stale_lock_with_empty_buffer_is_no_op(self):
        """
         Regression for the crash that cost a packet: the old code read
         self._messages[uid][0] here, so with no buffered packet it raised
         IndexError (KeyError for an unknown uid), the broad except caught it
         and acknowledged the packet that was being delivered right now.
         """
        p = {'uid': 'dev1', 'time': self.timeAt(9)}
        self.manager._messages['dev1'] = deque()
        self.lockStale('dev1')
        self.manager.sendMessage('dev1', p)
        # nothing is buffered: nothing goes downstream, and the device is not
        # left claimed until the next timeout either
        self.assertEqual(balancer.broker.sent, [],
            'a packet that is not buffered was sent')
        self.assertNotIn('dev1', self.manager._messagesLocks,
            'the device stayed locked')
        self.assertEqual(self.manager._bufferedCount, 0)
        # an uid that was never seen must not explode either
        unknown = {'uid': 'dev42', 'time': self.timeAt(10)}
        self.manager.sendMessage('dev42', unknown)
        self.assertEqual(balancer.broker.sent, [])
        self.assertEqual(self.manager._bufferedCount, 0)
        # and a packet that does arrive goes downstream at once, unacknowledged
        message = FakeMessage()
        self.manager.threadReceiverOnMessage(p, message)
        self.assertEqual(balancer.broker.sent, [p])
        self.assertEqual(message.state, 'RECEIVED', 'acked too early')
        self.assertEqual(self.inFlightTime('dev1'), self.timeAt(9))

    def test_clear_releases_device_and_slot(self):
        """sendMessage(uid, None) is the "forget this device" call."""
        self.feed('dev1', 2)
        self.manager.sendMessage('dev1', None)
        self.assertNotIn('dev1', self.manager._messagesLocks)
        self.assertNotIn('dev1', self.manager._inFlight)
        # the buffered packet is not lost: it is still unacknowledged, and the
        # next packet of the device is claimed in FIFO order
        self.assertEqual(self.buffered('dev1'), 1)
        p = {'uid': 'dev1', 'time': self.timeAt(9)}
        self.manager.threadReceiverOnMessage(p, FakeMessage())
        self.assertEqual(self.sentTimes(), [self.timeAt(0), self.timeAt(1)],
            'the oldest packet goes first, not the new one')
        self.manager.messageReceived('dev1')
        self.assertEqual(self.sentTimes(),
            [self.timeAt(0), self.timeAt(1), self.timeAt(9)])


if __name__ == '__main__':
    unittest.main()
