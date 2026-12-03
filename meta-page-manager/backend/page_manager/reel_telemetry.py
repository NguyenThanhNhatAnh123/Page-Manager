"""Allowlisted Reel HTTP counters in the native worker log."""
from datetime import datetime, timezone
import json
import logging
from uuid import UUID


class ReelTelemetry:
    def __init__(self, owner, request_id):
        self.owner = str(UUID(owner))
        self.request_id = str(UUID(request_id))

    def _record(self, event, operation, code=None):
        record = {'event': event, 'workspace': self.owner, 'request_id': self.request_id,
                  'operation': operation, 'utc': datetime.now(timezone.utc).isoformat()}
        if code is not None:
            record['code'] = int(code)
        logging.getLogger('uvicorn.error').info('reel_http %s', json.dumps(record, separators=(',', ':')))

    def rate_limit(self, operation, error):
        if error.status == 'rate_limited':
            self._record('rate_limit', operation, error.code if error.code is not None else 429)

    def trace_post(self, operation):
        async def trace(name, info):
            # httpcore emits this after writing the POST headers to the transport.
            # An upload has reached the wire even if its body or response is lost.
            if name in ('http11.send_request_headers.complete', 'http2.send_request_headers.complete'):
                self._record('post_sent', operation)
        return trace
