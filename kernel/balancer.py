# -*- coding: utf8 -*-
"""
@project   Maprox <http://www.maprox.net>
@info      Packet receive load balancer
@copyright 2013, Maprox LLC
"""

import time
import socket
import json

from collections import deque

from threading import Thread, Lock
from kernel.logger import log
from kernel.config import conf
from lib.broker import broker
from kombu import BrokerConnection, Queue

# --------------------------------------------------------------------

QUEUE_PREFIX = conf.environment + '.mon.device.packet'
QUEUE_MAX_TIMEOUT = 60 * 5 # 5 minutes

# Overflow log throttle (seconds), buffer limits are in conf/pipe.conf
OVERFLOW_LOG_INTERVAL = 5
# Buffer stats log interval (seconds)
STATS_LOG_INTERVAL = 60

# --------------------------------------------------------------------

class PacketReceiveBalancer:
    """
     Packet receive load balancer
    """
    _threadSignalRequest = None
    _threadSignalResponse = None

    def __init__(self):
        """
         Balancer initialization
         @return: PacketReceiveBalancer instance
        """
        log.debug('%s::__init__()', self.__class__)

    def run(self):
        """
         Starts balancer
         @return:
        """
        self._receiveManager = PacketReceiveManager()
        self.initControlThreads()

    def initControlThreads(self):
        """
         Initialize control threads
         @return:
        """
        log.debug('%s::initControlThreads()', self.__class__)
        # starting request signal thread
        self._threadSignalRequest = Thread(
            target = self.threadSignalRequestHandler)
        self._threadSignalRequest.start()
        # starting response signal thread
        self._threadSignalResponse = Thread(
            target = self.threadSignalResponseHandler)
        self._threadSignalResponse.start()

    def threadSignalRequestHandler(self):
        threadName = 'SignalRequestThread'
        signalQueueName = QUEUE_PREFIX + '.signal.request'
        signalRoutingKey = QUEUE_PREFIX + '.create.#'
        signalQueue = Queue(
            signalQueueName,
            exchange = broker._exchanges['mon.device'],
            routing_key = signalRoutingKey
        )
        log.debug('%s::started', threadName)
        while True:
            try:
                with BrokerConnection(conf.amqpConnection) as conn:
                    conn.connect()
                    conn.ensure_connection()
                    log.debug('%s::Connected to %s',
                        threadName, conf.amqpConnection)
                    try:
                        with conn.Consumer([signalQueue],
                               callbacks = [self.threadSignalRequestOnMessage],
                               prefetch_count = conf.balancerSignalPrefetchCount):
                            while True:
                                conn.ensure_connection()
                                conn.drain_events()
                    except Exception as E:
                        log.error('%s::%s', threadName, E)
                    conn.release()
                    log.debug('%s::Disconnected', threadName)
            except Exception as E:
                log.error('%s::%s', threadName, E)
                time.sleep(10) # sleep for 10 seconds after exception

    def threadSignalRequestOnMessage(self, body, message):
        """
         Executes when there is a packet in signal queue
         @param body: amqp message body
         @param message: message instance
        """
        threadName = 'SignalRequestThread'
        uid = 'unknown uid [!]'
        try:
            if isinstance(body, str):
                body = json.loads(body)
            if 'uid' in body:
                uid = body['uid']
            log.debug('%s:: > Signal for %s', threadName, uid)
            if uid:
                self._receiveManager.checkListeningForQueue(uid)
        except Exception as E:
            log.error('%s::%s', threadName, E)
        message.ack()

    def threadSignalResponseHandler(self):
        threadName = 'SignalResponseThread'
        signalRoutingKey = QUEUE_PREFIX + '.signal.response'
        signalQueue = Queue(
            signalRoutingKey,
            exchange = broker._exchanges['mon.device'],
            routing_key = signalRoutingKey
        )
        log.debug('%s::started', threadName)
        while True:
            try:
                with BrokerConnection(conf.amqpConnection) as conn:
                    conn.connect()
                    conn.ensure_connection()
                    log.debug('%s::Connected to %s',
                        threadName, conf.amqpConnection)
                    try:
                        with conn.Consumer([signalQueue],
                            callbacks = [self.threadSignalResponseOnMessage],
                            prefetch_count = conf.balancerSignalPrefetchCount):
                            while True:
                                conn.ensure_connection()
                                conn.drain_events()
                    except Exception as E:
                        log.error('%s::%s', threadName, E)
                    conn.release()
                    log.debug('%s::Disconnected', threadName)
            except Exception as E:
                log.error('%s::%s', threadName, E)
                time.sleep(10) # sleep for 10 seconds after exception

    def threadSignalResponseOnMessage(self, body, message):
        """
         Executes when there is an answer in signal queue
         @param body: amqp message body
         @param message: message instance
        """
        threadName = 'SignalResponseThread'
        uid = 'unknown uid [!]'
        try:
            if isinstance(body, str):
                body = json.loads(body)
            if 'uid' in body:
                uid = body['uid']
            log.debug('%s:: < Signal for %s', threadName, uid)
            if uid:
                self._receiveManager.checkListeningForQueue(uid)
                self._receiveManager.messageReceived(uid)
        except Exception as E:
            log.error('%s::%s', threadName, E)
        message.ack()


# --------------------------------------------------------------------

class PacketReceiveManager:
    """
     Factory for packet receivers classes

     Packets are buffered in memory until the downstream worker confirms
     them (signal.response). To keep that buffer bounded, two limits are
     used:
      - AMQP QoS prefetch_count: RabbitMQ (>= 3.3, non-global QoS) applies
        it per consumer, so each device queue can have at most
        balancerPrefetchCount unacknowledged packets in this process;
      - balancerBufferLimitPerUid / balancerBufferLimitTotal: hard cap of
        self._messages. When it is reached, the incoming packet is put back
        into its queue (basic_reject requeue=True) instead of being buffered,
        so the backlog stays on the broker and the pod does not OOM. With the
        defaults the per device cap is a disabled default (prefetchCount ==
        bufferLimitPerUid, so the broker stops delivering earlier); the total
        cap is the one that can actually fire.
    """
    _queues = None
    _messages = None
    _queuesListNew = None
    _bufferLock = None

    def __init__(self):
        """
         Class initialization
        """
        self._queues = {}
        self._messages = {}
        self._messagesLocks = {}
        self._queuesListNew = []
        # self._messages is written by ReceiverThread and drained by
        # SignalResponseThread, so it needs a real lock (the old
        # _messagesLocks is a uid -> timestamp map, not a Lock)
        self._bufferLock = Lock()
        self._bufferedCount = 0
        self._requeuedCount = 0
        self._lastOverflowLog = 0
        self._lastStatsLog = 0
        self.initReceiverThread()

    def initReceiverThread(self):
        """
         Initialize receiver thread
         @return:
        """
        log.debug('%s::initReceiverThread()', self.__class__)
        # starting request signal thread
        self._threadReceive = Thread(target = self.threadReceiveHandler)
        self._threadReceive.start()

    def threadReceiveHandler(self):
        threadName = 'ReceiverThread'
        log.debug('%s::started', threadName)
        while True:
            queues = []
            for key in self._queues:
                queues.append(self._queues[key])
            if not queues:
                time.sleep(2) # sleep for 2 seconds
                continue
            try:
                with BrokerConnection(conf.amqpConnection) as conn:
                    conn.connect()
                    conn.ensure_connection()
                    log.debug('%s::Connected to %s',
                        threadName, conf.amqpConnection)
                    try:
                        with conn.Consumer(queues, callbacks = [
                            self.threadReceiverOnMessage
                        ], prefetch_count = conf.balancerPrefetchCount) as consumer:
                            while True:
                                conn.ensure_connection()
                                try:
                                    conn.drain_events(timeout = 5) # 5 seconds
                                except socket.timeout:
                                    pass
                                self.appendNewQueues(consumer)
                                self.logBufferStats()
                    except Exception as E:
                        log.error('%s::%s', threadName, E)
                    conn.release()
                    log.debug('%s::Disconnected', threadName)
            except Exception as E:
                log.error('%s::%s', threadName, E)
                time.sleep(30) # sleep for 30 seconds after exception

    def appendNewQueues(self, consumer):
        """
         Check for new queues in the list
         @param consumer: Consumer instance
        """
        if self._queuesListNew:
            for queue in self._queuesListNew:
                consumer.add_queue(queue)
            consumer.consume()
        self._queuesListNew = []

    def threadReceiverOnMessage(self, body, message):
        """
         Executes when there is a packet in signal queue
         @param body: amqp message body
         @param message: message instance
        """
        threadName = 'ReceiverThread'
        uid = 'unknown uid [!]'
        try:
            if isinstance(body, str):
                body = json.loads(body)
            if 'uid' in body:
                uid = body['uid']
            if 'time' not in body:
                raise Exception('Incorrect packet structure')
            # store message to the queue (or put it back to the broker
            # when the in-memory buffer is full)
            if not self.storeMessage(uid, body, message):
                return
            log.debug('%s::Packet %s added %s', threadName, body['time'], uid)
            self.sendMessage(uid, body)
        except Exception as E:
            # The packet is acknowledged here, that is dropped: it is the
            # existing behaviour (a duplicate downstream is worse than a lost
            # packet, a separate decision), so at least make every loss
            # visible instead of logging the exception alone.
            log.warning('%s::%s - packet is acknowledged and dropped, uid: %s, '
                'body: %s', threadName, E, uid, str(body)[:120])
            message.ack()

    def storeMessage(self, uid, body, message):
        """
         Adds a packet to the in-memory buffer of its device
         @param uid: Device identifier
         @param body: packet body
         @param message: message instance
         @return: True if the packet was buffered, False if it was requeued
        """
        threadName = 'ReceiverThread'
        reason = None
        with self._bufferLock:
            buffer = self._messages.get(uid)
            size = len(buffer) if buffer is not None else 0
            if size >= conf.balancerBufferLimitPerUid:
                reason = 'per device limit (%s) reached' % \
                    conf.balancerBufferLimitPerUid
            elif self._bufferedCount >= conf.balancerBufferLimitTotal:
                reason = 'total limit (%s) reached' % \
                    conf.balancerBufferLimitTotal
            else:
                if buffer is None:
                    buffer = self._messages[uid] = deque()
                buffer.append({
                    "message": message,
                    "body": body
                })
                self._bufferedCount += 1
        if reason is None:
            return True

        # The packet is NOT acknowledged and NOT dropped: basic_reject with
        # requeue=True puts it back into its own queue, so the backlog stays
        # in RabbitMQ (28 MiB for 33.5k packets) instead of this pod (256 MiB
        # limit). Requeued packets are redelivered, no data is lost.
        #
        # Which branch is reached: with the defaults bufferLimitPerUid equals
        # prefetchCount, so the per device branch is a disabled default - the
        # broker never delivers the (limit + 1)-th unacknowledged packet into
        # the queue in the first place (ack happens after popleft and
        # broker.send, so unacknowledged >= buffered). It comes to life only
        # when BALANCER_PREFETCH_COUNT is raised above bufferLimitPerUid. What
        # can really fire is the total limit: 20 devices x 100 packets each.
        # A requeued packet is redelivered immediately, so an overflow under
        # the total limit spins as a requeue loop limited only by the broker
        # round trip and cpu: 200m of the pod. Cancelling the consumer of the
        # queue while it overflows is the fix for that, and it is deliberately
        # not done here (separate change, see the pull request).
        now = time.time()
        with self._bufferLock:
            self._requeuedCount += 1
            report = now - self._lastOverflowLog >= OVERFLOW_LOG_INTERVAL
            if report:
                self._lastOverflowLog = now
                buffered = self._bufferedCount
                requeued = self._requeuedCount
        if report:
            log.warning('%s::Buffer overflow for %s: %s, packet %s requeued '
                '(buffered: %s, requeued: %s)', threadName, uid, reason,
                body.get('time'), buffered, requeued)
        try:
            message.requeue()
        except Exception as E:
            # the message stays unacknowledged: RabbitMQ requeues it when
            # the connection is closed, so it is still not lost
            log.error('%s::Failed to requeue packet for %s: %s',
                threadName, uid, E)
        return False

    def logBufferStats(self):
        """
         Periodically reports buffer size, used to verify the effect of
         the prefetch/buffer limits (see k8s/README.md)
        """
        now = time.time()
        if now - self._lastStatsLog < STATS_LOG_INTERVAL:
            return
        self._lastStatsLog = now
        with self._bufferLock:
            devices = len(self._messages)
            buffered = self._bufferedCount
        log.info('ReceiverThread::Buffered %s packet(s) for %s device(s), '
            'requeued: %s, listening queues: %s, prefetch: %s, limits: %s/%s',
            buffered, devices, self._requeuedCount, len(self._queues),
            conf.balancerPrefetchCount, conf.balancerBufferLimitPerUid,
            conf.balancerBufferLimitTotal)

    def checkListeningForQueue(self, uid):
        """
         Checks if manager is already listening the queue for specified uid.
         If not, it begins to consume from appropriate queue.
         @param uid: Device identifier
         @return:
        """
        if uid in self._queues: return
        routingKey = QUEUE_PREFIX + '.create.' + uid
        log.debug('--- ADDING QUEUE ---: %s', routingKey)
        self._queues[uid] = Queue(
            routingKey,
            exchange = broker._exchanges['mon.device'],
            routing_key = routingKey
        )
        self._queuesListNew.append(self._queues[uid])

    def sendMessage(self, uid, body = None, ignoreFlag = False):
        """
         Send message to the broker
         @param uid: Device identifier
         @param body: New packet body
         @param ignoreFlag: Send message even if the checkFile is in progress
        """
        threadName = 'ReceiverThread'
        if not body:
            with self._bufferLock:
                self._messagesLocks.pop(uid, None)
            log.debug('%s::%s lock file cleared', threadName, uid)
            return

        # "A packet of this device is already on the way downstream": the flag
        # lives in _messagesLocks, which both ReceiverThread and
        # SignalResponseThread read and write, so the whole check-and-set runs
        # under the buffer lock. Without it both threads could see an unlocked
        # device and send two packets downstream at once.
        currentTime = time.time()
        unlockedByTimeout = False
        with self._bufferLock:
            isLocked = uid in self._messagesLocks and not ignoreFlag
            if isLocked:
                lockTime = self._messagesLocks[uid]
                isLocked = currentTime - lockTime < QUEUE_MAX_TIMEOUT
                if not isLocked:
                    unlockedByTimeout = True
                    # the lock is stale: send the oldest buffered packet
                    buffer = self._messages.get(uid)
                    if buffer:
                        body = buffer[0]['body']
            if not isLocked:
                self._messagesLocks[uid] = currentTime
        if unlockedByTimeout:
            log.debug('%s::%s is unlocked by timeout!', threadName, uid)
        if isLocked:
            log.debug('%s::%s is locked!', threadName, uid)
            return
        # outside the lock: broker.send() opens a new connection each call
        broker.send([body], 'mon.device.packet.receive')
        log.debug('%s::%s packet has been sent', threadName, uid)

    def messageReceived(self, uid):
        """
         Mark first message from queue as received and send next
         @param uid: Device identifier
        """
        first = None
        nextBody = None
        with self._bufferLock:
            buffer = self._messages.get(uid)
            if buffer:
                first = buffer.popleft()
                self._bufferedCount -= 1
                if buffer:
                    nextBody = buffer[0]['body']
            # a drained device does not need a buffer entry anymore
            if uid in self._messages and not self._messages[uid]:
                del self._messages[uid]
        if nextBody:
            log.debug('Got next message for %s: %s', uid, nextBody['time'])
        else:
            log.debug('Empty queue for %s', uid)
        self.sendMessage(uid, nextBody, True)
        # acknowledging happens only after the packet was passed downstream,
        # so the queue keeps its data if this pod dies
        if first:
            first['message'].ack()

# --------------------------------------------------------------------

class PacketReceiver:
    """
     Packet receiver class for particular devices
    """
    _manager = None
    _queue = None

    def __init__(self, manager, uid):
        """
         Receiver initialization
         @param manager:
         @param uid:
        """
        log.debug('%s::__init__(%s)', self.__class__, uid)
        self._manager = manager
        self._uid = uid
        self._queue = QUEUE_PREFIX + '.create.' + uid
        log.debug('Queue: %s', self._queue)

    def refresh(self):
        """
         Refresh connection
        """
        log.debug('%s[%s]::Refresh', 'PacketReceiver', self._uid)