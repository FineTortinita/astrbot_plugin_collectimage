"""AnimeTrace request totals and local-time hourly buckets."""

import math
import time
from datetime import datetime
from email.utils import parsedate_to_datetime


def parse_retry_after(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


def _hour(timestamp):
    now = datetime.fromtimestamp(timestamp)
    return int(timestamp) - now.minute * 60 - now.second


class TraceStats:
    def __init__(self, db):
        self.db = db
        self.hours = {}
        self.totals = db.get_meta('animetrace') if db else {}

    def reset(self):
        if self.db:
            self.db.save_trace_stats({})
        self.totals.clear()
        self.hours.clear()

    def record(self, *, latency=None, limit_reason='', error='', **increments):
        now = int(time.time())
        totals = self.totals.copy()
        if latency is not None:
            increments.update(total_requests=1, latency_ms=latency)
            totals['degraded'] = bool(error or limit_reason)
        if limit_reason:
            totals.update(last_rate_limit_at=now, last_rate_limit_reason=limit_reason[:250])
            increments['rate_limit_total'] = 1
        if error:
            totals.update(last_error_at=now, last_error=error[:250])
            increments['other_error_count'] = 1
        for name, value in increments.items():
            totals[name] = totals.get(name, 0) + value
        hour = _hour(now)
        counts = tuple(increments.get(key, 0) for key in
                       ('total_requests', 'success_count', 'rate_limit_total', 'retry_count'))
        if self.db:
            self.db.save_trace_stats(totals, hour, counts)
        else:
            previous = self.hours.get(hour, (0, 0, 0, 0))
            self.hours[hour] = tuple(a + b for a, b in zip(counts, previous))
        self.totals = totals

    def snapshot(self, state, config):
        now = time.time()
        remaining = max(0, math.ceil(state['cooldown_until'] - time.monotonic()))
        totals = self.totals
        counters = {key: totals.get(key, 0) for key in (
            'total_requests', 'success_count', 'empty_count', 'http_429_count',
            'rate_limit_box_count', 'rate_limit_total', 'retry_count', 'retry_recovered_count',
            'exhausted_count', 'cooldown_trigger_count', 'cooldown_skipped_count', 'other_error_count')}
        counters['avg_latency_ms'] = round(totals.get('latency_ms', 0) / max(1, counters['total_requests']), 2)
        start = _hour(now) - 23 * 3600
        rows = self.db.trace_hours(start) if self.db else self.hours
        hourly = []
        for stamp in range(start, start + 24 * 3600, 3600):
            date = datetime.fromtimestamp(stamp)
            requests, succeeded, limited, retries = rows.get(stamp, (0, 0, 0, 0))
            hourly.append(dict(hour=date.strftime('%Y-%m-%d %H:00'), label=date.strftime('%H:00'),
                               requests=requests, succeeded=succeeded, rate_limited=limited, retries=retries))
        status = 'degraded' if totals.get('degraded') else 'healthy'
        if state['retrying']:
            status = 'retrying'
        if remaining:
            status = 'cooldown'
        return dict(success=True, status=status, cooldown_active=bool(remaining),
                    cooldown_remaining_s=remaining, cooldown_until_ts=int(now + remaining) if remaining else 0,
                    retrying=state['retrying'], current_backoff_s=state['current_backoff_s'],
                    active_retry_attempt=state['active_retry_attempt'], queue_depth=state['queue_depth'],
                    config=config, counters=counters, hourly=hourly,
                    last_rate_limit_at=totals.get('last_rate_limit_at', 0),
                    last_rate_limit_reason=totals.get('last_rate_limit_reason', ''),
                    last_error_at=totals.get('last_error_at', 0), last_error=totals.get('last_error', ''))
