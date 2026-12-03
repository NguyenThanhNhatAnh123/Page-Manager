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
@pytest.mark.parametrize('provider_code',[613,80001,80004,None])
async def test_wire_posts_count_even_when_response_is_lost_and_never_log_request_contents(caplog,tmp_path,provider_code):
    caplog.set_level(logging.INFO,logger='uvicorn.error')
    owner, request = str(uuid4()), str(uuid4())
    accepted = []
    async def serve(reader, writer):
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            accepted.append(head.split(b' ',1)[0])
            if len(accepted)==1:
                raw=json.dumps({'error':{'code':provider_code}}).encode() if provider_code else b''
                writer.write(b'HTTP/1.1 429 Rate Limited\r\nConnection: close\r\nContent-Length: '+str(len(raw)).encode()+b'\r\n\r\n'+raw)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
    server=await asyncio.start_server(serve,'127.0.0.1',0)
    url='http://127.0.0.1:'+str(server.sockets[0].getsockname()[1])+'/fixture-url'
    async with server, ReelGraphClient() as graph:
        graph.telemetry=ReelTelemetry(owner,request,6)
        with pytest.raises(GraphError) as limited:
            await graph._post(url,'fixture-secret',fields={'upload_phase':'finish','description':'private-caption'})
        assert limited.value.status=='rate_limited'
        assert limited.value.code==(str(provider_code) if provider_code else None)
        if provider_code is None:assert isinstance(limited.value,GraphMutationUncertain)
        with pytest.raises(GraphMutationUncertain):
            await graph._post(url,'fixture-secret',fields={'upload_phase':'finish'})
    assert accepted==[b'POST',b'POST']
    lines=[r.getMessage() for r in caplog.records if r.getMessage().startswith('reel_http ')]
    assert len(lines)==4
    assert not any(secret in line for secret in ('fixture-secret','private-caption','fixture-url') for line in lines)
    log=tmp_path/'runtime.log';log.write_text('\n'.join(lines),encoding='utf-8')
    now=datetime.now(timezone.utc)
    result=summarize([log],now-timedelta(minutes=1),now+timedelta(seconds=1))
    assert result['rate_limits']=={owner:{provider_code or 429:1}}
    assert result['timings_by_publish_slots'][6]['finish']['samples']==1
    assert result['posts']==[dict(workspace=owner,request_id=request,counts={'finish':2},repeated_phase=True)]


@pytest.mark.asyncio
@pytest.mark.parametrize('code',[4,17,32,613,80001,80004,None,190])
async def test_get_counts_only_provider_limit_codes(caplog,tmp_path,code):
    caplog.set_level(logging.INFO,logger='uvicorn.error')
    async def handle(request):
        if code is None:return httpx.Response(429,text='private-error')
        return httpx.Response(400,json={'error':{'code':code,'message':'private-error'}})
    async with ReelGraphClient(transport=httpx.MockTransport(handle)) as graph:
        graph.telemetry=ReelTelemetry(str(uuid4()),str(uuid4()),4)
        with pytest.raises(GraphError):
            await graph.reel_status('fixture-secret','77','88')
    events=[json.loads(r.getMessage().partition('reel_http ')[2]) for r in caplog.records if r.getMessage().startswith('reel_http ')]
    bucket=code if code is not None else 429
    assert [(e['event'],e['operation'],e['code']) for e in events]==([] if code==190 else [('rate_limit','get',bucket)])
    lines=[r.getMessage() for r in caplog.records if r.getMessage().startswith('reel_http ')]
    assert all(secret not in line for line in lines for secret in ('fixture-secret','private-error','https://'))
    log=tmp_path/'runtime.log';log.write_text('\n'.join(lines),encoding='utf-8')
    now=datetime.now(timezone.utc)
    summary=summarize([log],now-timedelta(minutes=1),now+timedelta(seconds=1))
    assert summary['rate_limits']==({} if code==190 else {events[0]['workspace']:{bucket:1}})


@pytest.mark.asyncio
async def test_report_groups_latencies_by_tier_and_sums_each_requests_waits(caplog, tmp_path, monkeypatch):
    from page_manager import reel_telemetry
    caplog.set_level(logging.INFO, logger='uvicorn.error')
    clock = [0]
    monkeypatch.setattr(reel_telemetry, 'perf_counter_ns', lambda: clock[0])
    owner = str(uuid4())
    for tier, count in [(4, 10), (6, 1)]:
        for index in range(1, count + 1):
            telemetry = ReelTelemetry(owner, str(uuid4()), tier)
            telemetry.send_wait(1)
            telemetry.send_wait(index)
            for phase, scale in [('start', 1), ('upload', 10), ('finish', 2)]:
                trace = telemetry.trace_post(phase)
                info = {'url': 'https://private.invalid', 'token':'sensitive-token', 'caption':'secret-caption'}
                await trace('http2.send_request_headers.complete', info)
                clock[0] += index * scale * 1_000_000
                await trace('http2.receive_response_headers.complete', info)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('reel_http ')]
    assert all(secret not in line for line in lines for secret in ('private.invalid','sensitive-token','secret-caption'))
    log = tmp_path / 'runtime.log'
    log.write_text('\n'.join(lines), encoding='utf-8')
    now = datetime.now(timezone.utc)
    result = summarize([log], now - timedelta(minutes=1), now + timedelta(seconds=1))
    by_tier = result['timings_by_publish_slots']
    assert by_tier[4] == {
        'send_wait': {'samples':10, 'median_ms':6.5, 'p90_ms':10},
        'start': {'samples':10, 'median_ms':5.5, 'p90_ms':9},
        'upload': {'samples':10, 'median_ms':55, 'p90_ms':90},
        'finish': {'samples':10, 'median_ms':11, 'p90_ms':18},
    }
    assert by_tier[6]['upload'] == {'samples':1, 'median_ms':10, 'p90_ms':10}
    assert len(result['posts']) == 11 and not any(post['repeated_phase'] for post in result['posts'])
