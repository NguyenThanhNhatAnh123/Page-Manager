"""Exercise the real worker, tenant store and PostgreSQL. Meta is a local recording fake."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from tests.test_worker import ROOT, connect, make_job, runtime


def test_pilot_reload_is_exact_and_fails_closed(tmp_path,monkeypatch):
    from worker.publication import queue_pilot_owners
    monkeypatch.setenv('PM_VIDEO_MAINTENANCE_FILE',str(tmp_path/'maintenance'))
    owner=str(uuid4())
    path=tmp_path/'queue-pilot.json'
    assert queue_pilot_owners()==set()
    path.write_text(json.dumps([owner]),encoding='utf-8')
    assert queue_pilot_owners()=={owner}
    for value in ('*',[owner,'*'],None,[]):
        path.write_text(json.dumps(value),encoding='utf-8')
        assert queue_pilot_owners()==set()


class Provider:
    def __init__(self, scale):
        self.scale = scale
        self.active = self.peak = self.reads = self.read_peak = 0
        self.calls = Counter()
        self.receipts = {}
        self.overlap = False

    @asynccontextmanager
    async def write(self, phase, vid, seconds):
        self.calls[phase, vid] += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.overlap |= any('upload' in v and 'proof' not in v for k,v in self.receipts.items() if k != vid)
        try:
            await asyncio.sleep(seconds * self.scale)
            yield
        finally:
            self.active -= 1

    @asynccontextmanager
    async def client(self):
        yield self

    async def start_reel(self, token, pid):
        vid = str(100000 + len(self.receipts))
        self.receipts[vid] = {'pid':pid}
        async with self.write('start', vid, .2):
            return vid

    async def upload_reel(self, token, vid, path, size, *, sha256, before_send):
        before_send()
        async with self.write('upload', vid, 1.6):
            self.receipts[vid]['upload'] = time.monotonic()

    async def finish_reel(self, token, pid, vid, caption):
        async with self.write('finish', vid, .2):
            assert self.receipts[vid]['pid'] == pid
            self.receipts[vid]['finish'] = time.monotonic()

    async def reel_status(self, token, pid, vid):
        self.reads += 1
        self.read_peak = max(self.read_peak, self.reads)
        try:
            await asyncio.sleep(.1 * self.scale)
            row = self.receipts[vid]
            now = time.monotonic()
            ready = now - row['upload'] >= 8 * self.scale
            published = 'finish' in row and now - row['finish'] >= 12 * self.scale
            if published:
                row['proof'] = now
            return {'video_id':vid, 'owner_matches':row['pid']==pid, 'upload_complete':ready,
                    'published':published, 'published_url':'https://www.facebook.com/reel/'+vid if published else None}
        finally:
            self.reads -= 1


async def fake_token(graph, pid, source):
    return 'FixtureOnly', False


async def test_146_due_in_five_minutes(runtime, monkeypatch):
    registry, _, owners = runtime
    scale = 1 if os.environ.get('PM_QUEUE_REALTIME_TEST') == '1' else .05
    provider = Provider(scale)
    work = []
    templates = []
    for n, owner in enumerate(owners[:8]):
        ws = registry.get(owner)
        pid = str(80000+n)
        connect(ws, pid=pid)
        (seed, _), values = make_job(ws, pid=pid)
        ws.manager.store.reel_update(seed['id'],status='cancelled')
        monkeypatch.setattr(ws.manager, '_edit_token', fake_token)
        ws.scheduler.graph_factory = provider.client
        ws.scheduler.split_waits = True
        ws.scheduler.POLL_SECONDS = 3 * scale
        work.append(ws)
        templates.append(values)
    start = datetime.now(timezone.utc) + timedelta(seconds=4)
    ids = []
    for i in range(146):
        n = i % len(work)
        due = start + timedelta(seconds=(i//5)*10*scale)
        row,_ = work[n].manager.store.reel_create(dict(templates[n],request_id=str(uuid4()),scheduled_at=due.isoformat()))
        ids.append((n,row['id']))
    deadline = start + timedelta(seconds=max(120,360*scale))
    peak_parked = 0
    while datetime.now(timezone.utc) < deadline:
        for ws in work:
            ws.scheduler.tick()
            assert ws.scheduler.last_error is None
        peak_parked=max(peak_parked,sum(len(w.scheduler.waiting_meta) for w in work))
        if len(provider.receipts)==146 and all('proof' in r for r in provider.receipts.values()) and not any(w.scheduler.jobs for w in work):
            break
        await asyncio.sleep(max(.05,.5*scale))
    rows=[work[n].manager.store.reel_job(jid) for n,jid in ids]
    assert Counter(r['status'] for r in rows)=={'completed':146}
    assert len({r['video_id'] for r in rows})==len({r['request_id'] for r in rows})==146
    assert len(provider.calls)==438 and set(provider.calls.values())=={1}
    assert provider.peak==4 and provider.read_peak<=6 and peak_parked>=4 and provider.overlap
    elapsed=(datetime.now(timezone.utc)-start).total_seconds()
    print(f'146 completed; scale={scale}, elapsed={elapsed:.1f}s, peak writes={provider.peak}, peak reads={provider.read_peak}, peak parked={peak_parked}')


@pytest.mark.parametrize('index,cut,expected',[
    (8,'start','needs_review'),(9,'upload','needs_review'),(10,'finish','completed'),
    (11,'processing','completed'),(12,'verifying','completed'),
])
def test_process_loss_never_repeats_a_write(runtime,tmp_path,index,cut,expected):
    registry,_,owners=runtime
    owner=owners[index]
    ws=registry.get(owner)
    connect(ws)
    (job,_),_=make_job(ws)
    log=tmp_path/'provider.txt'
    script=Path(__file__).with_name('queue_crash_worker.py')
    env=dict(os.environ,DATABASE_URL=os.environ['PM_TEST_DATABASE_URL'])
    def run(cut):
        return subprocess.run([sys.executable,str(script),owner,str(job['id']),str(log),cut],cwd=ROOT,env=env,timeout=40).returncode
    assert run(cut)==73
    assert run('recover')==0
    assert run('recover')==0
    row=ws.manager.store.reel_job(job['id'])
    assert row['request_id']==job['request_id'] and row['status']==expected
    assert row['video_id']==(None if cut=='start' else '123456')
    sent=log.read_text().splitlines()
    expected_calls=['start'] if cut=='start' else ['start','upload'] if cut=='upload' else ['start','upload','finish']
    assert sent==expected_calls
