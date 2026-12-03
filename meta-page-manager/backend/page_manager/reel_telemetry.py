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

    def _record(self, event, operation, code=None, milliseconds=None, *, outcome=None, http_status=None):
        record = {'event': event, 'workspace': self.owner, 'request_id': self.request_id,
                  'operation': operation, 'utc': datetime.now(timezone.utc).isoformat()}
        record['publish_slots'] = self.publish_slots
        if milliseconds is not None:
            record['milliseconds'] = round(milliseconds, 3)
        if outcome is not None:
            record['outcome'] = outcome
        if http_status is not None:
            record['http_status'] = http_status
        if code is not None:
            record['code'] = int(code)
        logging.getLogger('uvicorn.error').info('reel_http %s', json.dumps(record, separators=(',', ':')))

    def publication_probe(self, outcome, error=None):
        allowed = {'rate_limited','server_error','provider_transient','timeout','network','get_error','video_id_mismatch',
                   'owner_conflict','provider_failed','published','pending'}
        if outcome not in allowed:
            raise ValueError('Unknown publication probe outcome')
        self._record('publication_probe', 'get', code=error.code if error else None,
                     outcome=outcome, http_status=error.http_status if error else None)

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
