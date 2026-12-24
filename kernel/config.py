# -*- coding: utf8 -*-
"""
@project   Maprox <http://www.maprox.net>
@info      Server configuration module
@copyright 2009-2025, Maprox LLC
"""

import os
import sys

if sys.version_info < (3, 0):
    from ConfigParser import ConfigParser
else:
    from configparser import ConfigParser

from kernel.logger import log
from kernel.options import options

conf = ConfigParser()
conf.optionxform = str


def getIntegerLimit(envName, section, option, default, minimum = 1):
    """
     Reads an integer limit: environment variable first, then pipe.conf,
     then the built-in default. Broken values and anything below `minimum`
     are replaced by a safe one, because in AMQP QoS 0 means "unlimited",
     which is exactly what made the balancer grow into an OOMKill.
    """
    raw = os.getenv(envName)
    if raw is None or not raw.strip():
        try:
            value = conf.getint(section, option, fallback = default)
        except Exception as E:
            log.warning("Config: %s/%s is not an integer (%s), using %s",
                section, option, E, default)
            value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            log.warning("Config: %s = '%s' is not an integer, using %s",
                envName, raw, default)
            value = default
    if value < minimum:
        log.warning("Config: limit %s = %s is below the minimum %s, using %s",
            envName, value, minimum, minimum)
        value = minimum
    return value


try:
    conf.read(options.pipeconf)

    # pipe settings
    conf.socketPacketLength = conf.getint("pipe", "socketPacketLength")
    conf.environment = os.getenv("PIPE_ENVIRONMENT", conf.get("pipe", "environment"))
    conf.hostName = os.getenv("PIPE_HOSTNAME", conf.get("pipe", "hostname"))
    conf.hostIp = os.getenv("PIPE_HOSTIP", conf.get("pipe", "hostip"))

    # redis settings
    conf.redisHost = os.getenv("REDIS_HOST", conf.get("redis", "host"))
    conf.redisPort = int(os.getenv("REDIS_PORT", conf.get("redis", "port")))
    conf.redisPassword = os.getenv("REDIS_PASS", conf.get("redis", "password"))

    # amqp settings
    # Формируем строку подключения из отдельных переменных
    amqp_username = os.getenv("AMQP_USERNAME", conf.get("amqp", "username"))
    amqp_password = os.getenv("AMQP_PASSWORD", conf.get("amqp", "password"))
    amqp_host = os.getenv("AMQP_HOST", conf.get("amqp", "host"))
    amqp_port = os.getenv("AMQP_PORT", conf.get("amqp", "port"))
    amqp_vhost = os.getenv("AMQP_VHOST", conf.get("amqp", "vhost"))

    conf.amqpConnection = f"amqp://{amqp_username}:{amqp_password}@{amqp_host}:{amqp_port}/{amqp_vhost}"

    # balancer settings: memory protection (see conf/pipe.conf [balancer])
    conf.balancerPrefetchCount = getIntegerLimit(
        "BALANCER_PREFETCH_COUNT", "balancer", "prefetchCount", 100)
    conf.balancerSignalPrefetchCount = getIntegerLimit(
        "BALANCER_SIGNAL_PREFETCH_COUNT", "balancer", "signalPrefetchCount", 50)
    conf.balancerBufferLimitPerUid = getIntegerLimit(
        "BALANCER_BUFFER_LIMIT_PER_UID", "balancer", "bufferLimitPerUid", 100)
    conf.balancerBufferLimitTotal = getIntegerLimit(
        "BALANCER_BUFFER_LIMIT_TOTAL", "balancer", "bufferLimitTotal", 2000)

    # default settings if not set up previously
    if not conf.hostIp:
        from lib.ip import get_ip
        conf.hostIp = get_ip()

    if not conf.hostName:
        conf.hostName = conf.hostIp

    if not conf.environment:
        conf.environment = 'production'

    if not options.handler:
        options.handler = os.getenv('PIPE_HANDLER')

    if options.handler:
        options.handlerconf = 'conf/handlers/' + options.handler + '.conf'

except Exception as E:
    log.critical("Error reading " + options.pipeconf + ": %s", E)
    exit(1)

try:
    conf.handler = options.handler
    if options.handlerconf:
        conf.read(options.handlerconf)
        if not conf.handler:
            # deprecated loading of handler alias
            conf.handler = conf.get('settings', 'handler')

    # server's base settings
    if options.port:
        conf.port = int(options.port)
    else:
        conf.port = int(os.getenv('PIPE_PORT', 0))

    if not conf.port and options.handlerconf:
        conf.port = conf.getint("general", "port")

except Exception as E:
    log.critical("Error reading " + options.handlerconf + ": %s", E)
    exit(1)
