"""Opt-in, Beat-only queue sampling on the SDK periodic reader thread."""
import logging
import os

logger = logging.getLogger(__name__)


def _read(app, names):
    # Never use the scheduler's connection or declare/create queues.
    with app.connection_for_read(connect_timeout=1) as conn:
        driver = conn.transport.driver_type
        if driver not in ('redis', 'amqp'):
            raise ValueError('unsupported broker')
        conn.transport_options = dict(conn.transport_options, socket_timeout=1,
                                      socket_connect_timeout=1, max_retries=0,
                                      read_timeout=1, write_timeout=1)
        conn.ensure_connection(max_retries=0)
        for name in names:
            try:
                with conn.channel() as channel:
                    if driver == 'redis':
                        # Kombu sums LLEN across its priority buckets and applies key prefixes.
                        count = channel._size(name)
                    else:
                        count = channel.queue_declare(queue=name, passive=True).message_count
                yield name, count
            except Exception as exc:
                logger.warning('Queue sample unavailable: %s (%s)', name, type(exc).__name__)


def register_depth(app, allowed):
    requested = {n.strip() for n in os.getenv('P0_DEPTH_QUEUES', '').split(',')}
    names = sorted(requested.intersection(allowed))
    if not names:
        return
    try:
        from opentelemetry.metrics import Observation, get_meter
    except ImportError:
        logger.warning('Queue sampling requires OpenTelemetry metrics')
        return

    def observe(options):
        try:
            return [Observation(count, {'queue': name}) for name, count in _read(app, names)]
        except Exception as exc:
            logger.warning('Broker sample unavailable (%s)', type(exc).__name__)
            return []

    get_meter('memorybear.p0').create_observable_gauge(
        'memorybear.celery.queue.depth', callbacks=[observe], unit='{task}'
    )
