"""Only loopback HTTP and synthetic Graph responses."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest

from page_manager.graph import GraphError, GraphMutationUncertain
from page_manager.reel_graph import ReelGraphClient
from page_manager.reel_telemetry import ReelTelemetry

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'v2'))
from scripts.reel_http_report import summarize


@pytest.mark.asyncio
async def test_wire_posts_count_even_when_response_is_lost_and_never_log_request_contents(caplog,tmp_path):
    caplog.set_level(logging.INFO,logger='uvicorn.error')
    owner, request = str(uuid4()), str(uuid4())
    accepted = []
    async def serve(reader, writer):
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            accepted.append(head.split(b' ',1)[0])
            if len(accepted)==1:
                raw=b'{"error":{"code":613}}'
                writer.write(b'HTTP/1.1 429 Rate Limited\r\nConnection: close\r\nContent-Length: '+str(len(raw)).encode()+b'\r\n\r\n'+raw)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
    server=await asyncio.start_server(serve,'127.0.0.1',0)
    url='http://127.0.0.1:'+str(server.sockets[0].getsockname()[1])+'/fixture-url'
    async with server, ReelGraphClient() as graph:
        graph.telemetry=ReelTelemetry(owner,request)
        with pytest.raises(GraphError) as limited:
            await graph._post(url,'fixture-secret',fields={'upload_phase':'finish','description':'private-caption'})
        assert limited.value.code=='613'
        with pytest.raises(GraphMutationUncertain):
            await graph._post(url,'fixture-secret',fields={'upload_phase':'finish'})
    assert accepted==[b'POST',b'POST']
    lines=[r.getMessage() for r in caplog.records if r.getMessage().startswith('reel_http ')]
    assert len(lines)==3
    assert not any(secret in line for secret in ('fixture-secret','private-caption','fixture-url') for line in lines)
    log=tmp_path/'runtime.log';log.write_text('\n'.join(lines),encoding='utf-8')
    now=datetime.now(timezone.utc)
    result=summarize([log],now-timedelta(minutes=1),now+timedelta(seconds=1))
    assert result['rate_limits']=={owner:{613:1}}
    assert result['posts']==[dict(workspace=owner,request_id=request,counts={'finish':2},repeated_phase=True)]


@pytest.mark.asyncio
@pytest.mark.parametrize('code',[4,17,32,613,190])
async def test_get_counts_only_provider_limit_codes(caplog,code):
    caplog.set_level(logging.INFO,logger='uvicorn.error')
    async def handle(request):return httpx.Response(400,json={'error':{'code':code,'message':'private-error'}})
    async with ReelGraphClient(transport=httpx.MockTransport(handle)) as graph:
        graph.telemetry=ReelTelemetry(str(uuid4()),str(uuid4()))
        with pytest.raises(GraphError):
            await graph.reel_status('fixture-secret','77','88')
    events=[json.loads(r.getMessage().partition('reel_http ')[2]) for r in caplog.records if r.getMessage().startswith('reel_http ')]
    assert [(e['event'],e['operation'],e['code']) for e in events]==([] if code==190 else [('rate_limit','get',code)])
