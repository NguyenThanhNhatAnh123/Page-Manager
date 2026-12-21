"""Upload backpressure tests use only fake video bytes and a disposable database."""
import asyncio
import os

import httpx
import pytest

from tests.test_worker import runtime as base_runtime


@pytest.fixture
def runtime(tmp_path_factory):
    yield from base_runtime.__wrapped__(tmp_path_factory)


VIDEO=b'\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42'+b'fake upload payload'


def headers(owner):
    return {'x-pm-internal':os.environ['PM_INTERNAL_KEY'],'x-pm-workspace':owner,
            'content-type':'application/octet-stream','x-filename':'upload.mp4',
            'content-length':str(len(VIDEO))}


async def test_stalled_upload_does_not_block_another_video_for_the_same_owner(runtime,monkeypatch):
    from worker import app as module
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    started=asyncio.Event();release=asyncio.Event()

    async def slow():
        started.set();yield VIDEO[:24]
        await release.wait();yield VIDEO[24:]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        first=asyncio.create_task(client.post('/api/reels/assets',headers=headers(owners[0]),content=slow()))
        second=None
        try:
            await asyncio.wait_for(started.wait(),5)
            second=asyncio.create_task(client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO))
            response=await asyncio.wait_for(asyncio.shield(second),2)
            assert response.status_code==201,response.text
            assert not first.done()
        finally:
            release.set()
            results=await asyncio.gather(first,*([second] if second else []))
        assert all(result.status_code==201 for result in results)
        assert results[0].json()['asset']['id']==results[1].json()['asset']['id']
        assert len(registry.get(owners[0]).assets.list())==1


async def test_extra_upload_is_rejected_promptly_and_other_owner_is_unaffected(runtime,monkeypatch):
    from worker import app as module
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    release=asyncio.Event();started=[asyncio.Event() for _ in range(4)]
    async def slow(index):
        started[index].set();yield VIDEO[:24]
        await release.wait();yield VIDEO[24:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        tasks=[asyncio.create_task(client.post('/api/reels/assets',headers=headers(owners[0]),content=slow(i))) for i in range(4)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)),5)
            rejected=await asyncio.wait_for(client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO),2)
            assert rejected.status_code==429 and rejected.headers['retry-after']=='5'
            assert rejected.json()['code']=='video_upload_busy'
            other=await client.post('/api/reels/assets',headers=headers(owners[1]),content=VIDEO)
            assert other.status_code==201
        finally:
            release.set();results=await asyncio.gather(*tasks)
        assert all(response.status_code==201 for response in results)
        assert registry.video_uploads.active==0 and not registry.video_uploads.owners
        assert other.json()['asset']['id']!=results[0].json()['asset']['id']


async def test_pending_upload_reserves_quota_and_releases_it_after_completion(runtime,monkeypatch):
    from worker import app as module
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    monkeypatch.setenv('PM_QUOTA_BYTES',str(len(VIDEO)*2-1))
    started=asyncio.Event();release=asyncio.Event()
    async def slow():
        started.set();yield VIDEO[:24]
        await release.wait();yield VIDEO[24:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        first=asyncio.create_task(client.post('/api/reels/assets',headers=headers(owners[0]),content=slow()))
        try:
            await asyncio.wait_for(started.wait(),5)
            rejected=await client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO)
            assert rejected.status_code==413 and rejected.json()['code']=='quota_exceeded'
        finally:
            release.set();response=await first
        assert response.status_code==201
        assert registry.video_uploads.active==0 and registry.video_uploads.reserved(owners[0])==0
        monkeypatch.setenv('PM_QUOTA_BYTES',str(len(VIDEO)*2))
        retry=await client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO)
        assert retry.status_code==201 and retry.json()['asset']['id']==response.json()['asset']['id']


async def test_idle_body_returns_408_and_cleans_files_and_reservations(runtime,monkeypatch):
    from worker import app as module
    from worker import video_uploads
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    monkeypatch.setattr(video_uploads,'IDLE_SECONDS',.1)
    never=asyncio.Event()
    async def slow():
        yield VIDEO[:24];await never.wait();yield VIDEO[24:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        response=await asyncio.wait_for(client.post('/api/reels/assets',headers=headers(owners[0]),content=slow()),5)
        assert response.status_code==408 and response.json()['code']=='video_upload_timeout'
        workspace=registry.get(owners[0])
        assert list(workspace.assets.files.root.iterdir())==[]
        assert registry.video_uploads.active==0 and not registry.video_uploads.owners
        retry=await client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO)
        assert retry.status_code==201


async def test_cancelled_client_releases_capacity_and_removes_partial_file(runtime,monkeypatch):
    from worker import app as module
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    started=asyncio.Event();never=asyncio.Event()
    async def slow():
        started.set();yield VIDEO[:24]
        await never.wait();yield VIDEO[24:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        task=asyncio.create_task(client.post('/api/reels/assets',headers=headers(owners[0]),content=slow()))
        await asyncio.wait_for(started.wait(),5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert registry.video_uploads.active==0 and not registry.video_uploads.owners
        assert list(registry.get(owners[0]).assets.files.root.iterdir())==[]
        assert (await client.post('/api/reels/assets',headers=headers(owners[0]),content=VIDEO)).status_code==201


async def test_unknown_length_reserves_maximum_and_invalid_length_creates_no_file(runtime,monkeypatch):
    from worker import app as module
    from page_manager.reel_assets import MAX_VIDEO_BYTES
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    monkeypatch.setenv('PM_QUOTA_BYTES',str(MAX_VIDEO_BYTES-1))
    async def stream():yield VIDEO
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        unknown={key:value for key,value in headers(owners[0]).items() if key!='content-length'}
        response=await client.post('/api/reels/assets',headers=unknown,content=stream())
        assert response.status_code==413 and response.json()['code']=='quota_exceeded'
        for length in ('invalid','0','-1',str(MAX_VIDEO_BYTES+1)):
            invalid=await client.post('/api/reels/assets',headers=headers(owners[0])|{'content-length':length},content=VIDEO)
            assert invalid.status_code in (413,422)
        assert registry.video_uploads.active==0 and not registry.video_uploads.owners
        assert list(registry.get(owners[0]).assets.files.root.iterdir())==[]


async def test_global_upload_capacity_is_bounded_and_returns_after_exception(monkeypatch):
    from worker import video_uploads
    from page_manager.errors import AppError
    monkeypatch.setattr(video_uploads,'MAX_TOTAL',2)
    slots=video_uploads.VideoUploads()
    with pytest.raises(RuntimeError):
        with slots.reserve('one',10),slots.reserve('two',20):
            with pytest.raises(AppError) as busy:
                with slots.reserve('three',30):pytest.fail('No capacity')
            assert busy.value.status_code==429
            assert slots.reserved('one')==10 and slots.reserved('two')==20
            raise RuntimeError('caller disconnected')
    assert slots.active==0 and not slots.owners


async def test_queue_skips_full_owner_and_reclaims_cancelled_ticket(monkeypatch):
    from worker import video_uploads as uploads
    from page_manager.errors import AppError
    monkeypatch.setattr(uploads,'MAX_TOTAL',2)
    monkeypatch.setattr(uploads,'MAX_PER_OWNER',1)
    monkeypatch.setattr(uploads,'WAIT_PER_OWNER',2)
    gate=uploads.VideoUploads()
    seen=[]
    async def send(owner,label):
        async with gate.admit(owner,10):
            seen.append(label)
    with gate.reserve('a',1):
        with gate.reserve('b',1):
            first=asyncio.create_task(send('a',1))
            second=asyncio.create_task(send('a',2))
            other=asyncio.create_task(send('c',3))
            await asyncio.sleep(0)
            assert len(gate.waiters)==3 and gate.reserved('a')==1
            with pytest.raises(AppError) as full:await send('a',4)
            assert full.value.status_code==429
            first.cancel()
            with pytest.raises(asyncio.CancelledError):await first
        await other
        assert seen==[3]
    await second
    assert seen==[3,2] and not gate.waiters and not gate.owners


async def test_four_concurrent_uploads_and_fifth_waiter_deduplicate(runtime,monkeypatch):
    from worker import app as module
    registry,app,owners=runtime
    registry.get(owners[0])
    monkeypatch.setattr(module,'registry',registry)
    release=asyncio.Event()
    entered=[asyncio.Event() for _ in range(4)]
    async def slow(i):
        entered[i].set()
        yield VIDEO[:24]
        await release.wait()
        yield VIDEO[24:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        async def send(body):
            return await client.post('/api/reels/assets',headers=headers(owners[0]),content=body)
        sends=[asyncio.create_task(send(slow(i))) for i in range(4)]
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(*(e.wait() for e in entered))
                sends.append(asyncio.create_task(send(VIDEO)))
                while not registry.video_uploads.waiters:await asyncio.sleep(.005)
                assert registry.video_uploads.active==4
        finally:
            release.set()
            results=await asyncio.gather(*sends)
        assert all(r.status_code==201 for r in results)
        assert len({r.json()['asset']['id'] for r in results})==1
        assert not registry.video_uploads.waiters and not registry.video_uploads.owners


def test_client_retries_only_explicit_busy_and_preserves_order(tmp_path,monkeypatch):
    from scripts import upload_videos
    calls=[];delays=[]
    def handle(request):
        calls.append(request.read())
        if len(calls)==1:
            return httpx.Response(429,json={'code':'video_upload_busy'},headers={'Retry-After':'7'})
        if len(calls)==2:return httpx.Response(201,json={'asset':{'id':'same'}})
        raise httpx.ReadTimeout('lost response')
    monkeypatch.setattr(upload_videos.time,'sleep',delays.append)
    path=tmp_path/'fake.mp4';path.write_bytes(VIDEO)
    with httpx.Client(base_url='https://test',transport=httpx.MockTransport(handle)) as client:
        assert upload_videos.upload_batch(client,[path])==[{'asset_id':'same'}]
        assert upload_videos.upload_batch(client,[path])==[{'check_library':True}]
    assert calls==[VIDEO]*3 and len(delays)==1 and 7<=delays[0]<=8


async def test_slow_report_and_file_sync_do_not_block_health(runtime,monkeypatch):
    import threading
    from page_manager import reel_assets
    from worker import app as module
    registry,app,owners=runtime
    monkeypatch.setattr(module,'registry',registry)
    workspace=registry.get(owners[0])
    loop=asyncio.get_running_loop()
    entered=[asyncio.Event(),asyncio.Event()]
    release=threading.Event()
    def hold(i,fn):
        def wrapped(*args,**kwargs):
            loop.call_soon_threadsafe(entered[i].set)
            assert release.wait(5)
            return fn(*args,**kwargs)
        return wrapped
    monkeypatch.setattr(workspace.analytics,'list',hold(0,workspace.analytics.list))
    monkeypatch.setattr(reel_assets,'_sync',hold(1,reel_assets._sync))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        h=headers(owners[0])
        registry.last_tick=loop.time()
        tasks=[asyncio.create_task(client.get('/api/analytics',headers=h)),
               asyncio.create_task(client.post('/api/reels/assets',headers=h,content=VIDEO))]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)),3)
            assert (await asyncio.wait_for(client.get('/health',headers=h),1)).status_code==200
            assert not any(task.done() for task in tasks)
        finally:
            release.set()
            results=await asyncio.gather(*tasks)
        assert [r.status_code for r in results]==[200,201]
