"""Disposable subprocess for hard-crash tests. No real network requests."""
import asyncio
import os
from pathlib import Path
import sys

if not os.environ.get('PM_TEST_DATABASE_URL') or os.environ['DATABASE_URL']!=os.environ['PM_TEST_DATABASE_URL']:
    raise RuntimeError('Explicit disposable database required')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from worker.app import Registry

owner, jid, filename, cut = sys.argv[1:]
journal = Path(filename)


class Graph:
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass

    def record(self,phase):
        with journal.open('a') as f:
            f.write(phase+'\n')
            f.flush()
            os.fsync(f.fileno())
        if cut==phase:
            os._exit(73)

    async def start_reel(self,*args):
        self.record('start')
        return '123456'

    async def upload_reel(self,*args,before_send,**kwargs):
        before_send()
        self.record('upload')

    async def finish_reel(self,*args):
        self.record('finish')

    async def reel_status(self,token,pid,vid):
        published='finish' in journal.read_text().splitlines()
        if cut==('verifying' if published else 'processing'):
            os._exit(73)
        return {'video_id':vid,'owner_matches':True,'published':published,'upload_complete':True,
                'published_url':'https://www.facebook.com/reel/'+vid if published else None}


async def main():
    ws=Registry().get(owner)
    sch=ws.scheduler
    sch.split_waits=True
    sch.graph_factory=Graph
    sch.POLL_ATTEMPTS=1
    async def fake_token(*args):
        return 'FixtureOnly', False
    ws.manager._edit_token=fake_token
    row=ws.manager.store.reel_job(int(jid))
    if row['status']=='needs_review' and row['video_id']:
        # A lost upload ACK can never have publication proof in this fake provider.
        if not row['checkpoint'].get('upload_ack'):
            sch.meta_wait_seconds['publication']=1
        await sch.verify(int(jid))
    else:
        sch.tick()
    await asyncio.gather(*sch.jobs.values())


asyncio.run(main())
