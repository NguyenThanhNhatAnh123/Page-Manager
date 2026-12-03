"""One status GET, an exact job binding and a conditional local completion."""
from datetime import datetime, timedelta, timezone
import os

import httpx
import psycopg
from psycopg.rows import dict_row
import pytest

from tests.test_worker import connect, make_job, runtime
from scripts.reconcile_reel import reconcile
from page_manager.reel_graph import ReelGraphClient


@pytest.fixture(scope='module')
def workspace(runtime):
    registry, _, owners = runtime
    ws = registry.get(owners[0])
    connect(ws)
    return ws


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['published', 'dry_run', 'missing_permalink', 'wrong_page',
                                  'unpublished', 'rate_limit', 'changed', 'missing_ack', 'no_video'])
async def test_reconcile_selected_job_once(workspace, case):
    store = workspace.manager.store
    (job, _), _ = make_job(workspace)
    checkpoint = {'finish_attempted': True, 'finish_ack': case != 'missing_ack'}
    store.reel_checkpoint(job['id'], checkpoint, status='needs_review', step='review',
                          video_id=None if case=='no_video' else '999')
    before = store.reel_job(job['id'])
    calls = []
    posted = datetime.now(timezone.utc)-timedelta(hours=2)

    def status(request):
        calls.append((request.method, request.url.path.rsplit('/',1)[-1]))
        if case=='rate_limit':
            return httpx.Response(429)
        if case=='changed':
            store.reel_checkpoint(job['id'], {'cancel_requested':True}, status='needs_review')
        body = {'id':'999', 'published':case!='unpublished', 'from':{'id':'888' if case=='wrong_page' else '555'},
                'status':{'processing_phase':{'status':'complete'}, 'uploading_phase':{'status':'complete'},
                          'publishing_phase':{'status':'complete','publish_time':posted.isoformat()}}}
        if case!='missing_permalink':
            body['permalink_url']='/reel/999'
        return httpx.Response(200,json=body)

    with psycopg.connect(os.environ['PM_TEST_DATABASE_URL'],autocommit=True,row_factory=dict_row) as db:
        async with ReelGraphClient(transport=httpx.MockTransport(status)) as graph:
            async def run():
                return await reconcile(db, workspace.owner, job['request_id'], graph,
                                       workspace.manager.secrets, apply=case!='dry_run')
            result=await run()
            if case=='published':
                assert result=='completed' and await run()=='ineligible_or_source_unavailable'
    after=store.reel_job(job['id'])
    assert calls==([] if case in ('missing_ack','no_video') else [('GET','999')])
    assert (after['request_id'],after['video_id'])==(before['request_id'],before['video_id'])
    if case=='published':
        assert after['status']==after['step']=='completed'
        assert after['checkpoint']==before['checkpoint']
        assert datetime.fromisoformat(after['finished_at'])==posted
    elif case=='changed':
        assert result=='changed_during_read' and after['checkpoint']['cancel_requested']
        assert after['status']=='needs_review'
    else:
        assert result==('verified' if case=='dry_run' else 'ineligible_or_source_unavailable'
                        if case in ('missing_ack','no_video') else 'unconfirmed')
        assert after==before
