"""Allowlisted Reel HTTP counters in the native worker log."""
from datetime import datetime, timezone
import json
import logging
from time import perf_counter_ns
from uuid import UUID


class ReelTelemetry:
    def __init__(self, owner, request_id, publish_slots):
        self.publish_slots = publish_slots
        self.owner = str(UUID(owner))
        self.request_id = str(UUID(request_id))

    def _record(self, event, operation, code=None, milliseconds=None):
        record = {'event': event, 'workspace': self.owner, 'request_id': self.request_id,
                  'operation': operation, 'utc': datetime.now(timezone.utc).isoformat()}
        record['publish_slots'] = self.publish_slots
        if milliseconds is not None:
            record['milliseconds'] = round(milliseconds, 3)
        if code is not None:
            record['code'] = int(code)
        logging.getLogger('uvicorn.error').info('reel_http %s', json.dumps(record, separators=(',', ':')))

    def send_wait(self, milliseconds):
        self._record('send_wait', 'acquire', milliseconds=milliseconds)

    def rate_limit(self, operation, error):
        if error.status == 'rate_limited':
            self._record('rate_limit', operation, error.code if error.code is not None else 429)

    def trace_post(self, operation):
        sent_at = None

        async def trace(name, info):
            nonlocal sent_at
            # httpcore emits this after writing the POST headers to the transport.
            # An upload has reached the wire even if its body or response is lost.
            if name in ('http11.send_request_headers.complete', 'http2.send_request_headers.complete'):
                sent_at = perf_counter_ns()
                self._record('post_sent', operation)
            elif sent_at is not None and name in ('http11.receive_response_headers.complete', 'http2.receive_response_headers.complete'):
                self._record('post_response', operation, milliseconds=(perf_counter_ns() - sent_at) / 1_000_000)
                sent_at = None
        return trace
