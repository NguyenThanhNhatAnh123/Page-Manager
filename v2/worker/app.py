"""Private Python Meta worker. All public access is through the Rust gateway."""
import asyncio
from contextlib import asynccontextmanager,suppress,nullcontext
from datetime import datetime,timezone
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.parse import unquote
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv
from fastapi import FastAPI,Request,Query,HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse,FileResponse,StreamingResponse,Response
from pydantic import BaseModel,ConfigDict,Field

ROOT=Path(__file__).resolve().parents[1]
if os.environ.get('PM_NATIVE_RUNTIME')!='1':load_dotenv(ROOT/'.env')
sys.path.insert(0,str(ROOT.parent/'meta-page-manager'/'backend'))
from page_manager.service import PageManager
from page_manager.errors import AppError
from page_manager.inputs import ConnectionInput,ConnectionUpdate,PageRefresh,PageEdit,PageEditSource,PageManagementRevision
from page_manager.postgres import prepare,pooled_connection,close_pools
from page_manager.reel_assets import TokenReelAssets,ReelAssetError,ReelAssetTooLarge,MAX_VIDEO_BYTES
from .workspace_secrets import SecretBox
from .publication import DirectReelInput as TokenReelInput,DirectReelScheduler,configured_slots,ensure_meta_writes_allowed,queue_pilot_owners
from page_manager.avatars import PageAvatars,AvatarUnavailable
from .analytics import Analytics,ID
from .catalog import ranked_pages,calendar_groups
from .sync_schedule import interval_hours,enqueue_due
from .page_images import PageImageCache,image_workspace,image_retention_loop
from .video_library import VideoLibrary,video_workspace,retention_days,retention_loop,assert_directory,maintenance
from .video_uploads import VideoUploads,UploadTimedOut,receiving


def central():return pooled_connection(os.environ['DATABASE_URL'])


def central_lease():
    # The scheduler's advisory-lock lease outlives any pooled checkout, so it
    # must be a dedicated raw connection that is never returned to the pool.
    return psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,connect_timeout=5,prepare_threshold=None)


class Workspace:
    def __init__(self,owner,registry):
        self.owner=str(UUID(owner));self.namespace='w_'+UUID(owner).hex
        base=Path(os.environ.get('PM_DATA_DIR',ROOT/'data')).resolve()
        self.root=base/self.owner;self.root.mkdir(parents=True,exist_ok=True)
        if self.root.is_symlink() or self.root.resolve().parent!=base:raise ValueError('Unsafe workspace directory')
        prepare(os.environ['DATABASE_URL'],self.namespace)
        self.manager=PageManager(self.root,database_url=os.environ['DATABASE_URL'],namespace=self.namespace,
            secret_box=SecretBox(owner),graph_version=os.environ.get('PM_GRAPH_VERSION','v26.0'))
        self.manager.page_locks=registry.page_locks
        self.manager.capacity=registry.read_slots
        self.assets=VideoLibrary(video_workspace(self.owner,self.root),self.manager.store)
        self.scheduler=DirectReelScheduler(self.manager,self.assets)
        self.scheduler.telemetry_owner=self.owner
        self.scheduler.poll_slots=registry.reel_poll_slots
        self.scheduler.capacity=registry.publish_slots
        self.analytics=Analytics(self.manager,registry.analytics_slots)
        self.avatars=PageAvatars(self.manager)
        self.invalidate_avatar=registry.invalidate_avatar
        self.images=PageImageCache(image_workspace(self.owner,self.root),capacity=registry.image_slots)
        self.report_slots=registry.report_slots
        self.lock=asyncio.Lock();self.sync_lock=asyncio.Lock()


class Registry:
    def __init__(self):
        self.workspaces={};self.sync_tasks={};self.page_locks={}
        self.reel_poll_slots = configured_slots('PM_REEL_POLL_SLOTS', 6, 30)
        self.owner_cursor=0
        self.publish_slots = configured_slots('PM_PUBLISH_SLOTS', 4, 20)
        self.read_slots=asyncio.Semaphore(6);self.analytics_slots=asyncio.Semaphore(2)
        self.image_slots=asyncio.Semaphore(2)
        self.sync_slots=asyncio.Semaphore(2)
        self.video_uploads=VideoUploads()
        self.report_slots=asyncio.Semaphore(3)
        self.last_tick=0.;self.closing=False;self.error=False;self.last_error_type=None;self.lease=None;self.next_auto_check=0.
    def get(self,owner):
        if owner not in self.workspaces:self.workspaces[owner]=Workspace(owner,self)
        return self.workspaces[owner]
    def invalidate_avatar(self,page_id):
        for workspace in self.workspaces.values():workspace.avatars.invalidate(page_id)
    async def sync(self,workspace,requested_at):
        # Concurrent logins remain durable, while only two owner refreshes may
        # compete with interactive requests and scheduler ticks at once.
        async with self.sync_slots:
            await self._sync(workspace,requested_at)
    @staticmethod
    def _claim_sync(owner,requested_at):
        with central() as db:
            return db.execute("""UPDATE public.pm_sync_requests SET status='running',started_at=now(),message=NULL
                WHERE user_id=%s AND requested_at=%s AND status='pending'
                AND requested_at>COALESCE(processed_at,'epoch'::timestamptz)
                AND EXISTS(SELECT 1 FROM public.pm_users WHERE id=%s AND active) RETURNING 1""",
                (owner,requested_at,owner)).fetchone()
    @staticmethod
    def _imminent_job(workspace,cid):
        with workspace.manager.store.connect() as db:
            return db.execute("SELECT 1 FROM reel_jobs WHERE connection_id=? AND status='scheduled' AND scheduled_at<=? LIMIT 1",
                (cid,(datetime.now(timezone.utc)+timedelta(minutes=2)).isoformat())).fetchone()
    @staticmethod
    def _finish_sync(owner,requested_at,result):
        with central() as db:db.execute("UPDATE public.pm_sync_requests SET processed_at=%s,finished_at=now(),next_auto_at=now()+%s*interval '1 hour',status='completed',refreshed=%s,unavailable=%s,message=%s WHERE user_id=%s",(requested_at,interval_hours(),result['refreshed'],result['unavailable'],'Một số chỉ số chưa đọc được; giữ số liệu gần nhất.' if result['unavailable'] or result.get('unavailable_pages') else None,owner))
    @staticmethod
    def _fail_sync(owner,requested_at):
        with central() as db:db.execute("UPDATE public.pm_sync_requests SET processed_at=%s,finished_at=now(),next_auto_at=now()+%s*interval '1 hour',status='error',message='Chưa đồng bộ được. Kiểm tra kết nối và thử lại.' WHERE user_id=%s",(requested_at,interval_hours(),owner))
    @staticmethod
    def _requeue_sync(owner,requested_at):
        with central() as db:db.execute("UPDATE public.pm_sync_requests SET status='pending',started_at=NULL WHERE user_id=%s AND requested_at=%s AND status='running'",(owner,requested_at))
    async def _sync(self,workspace,requested_at):
        owner=workspace.owner
        claim=asyncio.create_task(asyncio.to_thread(self._claim_sync,owner,requested_at))
        try:
            claimed=await asyncio.shield(claim)
            if not claimed:return
            async with workspace.sync_lock:
                connections=(await asyncio.to_thread(workspace.manager.connections,limit=100))['items']
                for connection in connections:
                    if connection['connected']:
                        # A regular requested sync may restore a throttled source even
                        # with overdue jobs. Publication never retries a write here.
                        if connection.get('status')=='rate_limited' or not await asyncio.to_thread(self._imminent_job,workspace,connection['id']):
                            with suppress(AppError):await workspace.manager.sync(connection['id'])
                result=await workspace.analytics.refresh()
            await asyncio.to_thread(self._finish_sync,owner,requested_at,result)
        except asyncio.CancelledError:
            # The driver cannot cancel its running thread. Wait for the claim
            # before requeuing so it cannot commit 'running' after cleanup.
            with suppress(Exception):await claim
            with suppress(Exception):
                await asyncio.to_thread(self._requeue_sync,owner,requested_at)
            raise
        except Exception:
            await asyncio.to_thread(self._fail_sync,owner,requested_at)
    @staticmethod
    def _poll_central():
        with central() as db:
            users=db.execute('SELECT id FROM public.pm_users WHERE active=TRUE ORDER BY id').fetchall()
            pending=db.execute("SELECT s.user_id,s.requested_at FROM public.pm_sync_requests s JOIN public.pm_users u ON u.id=s.user_id WHERE u.active AND s.requested_at>COALESCE(s.processed_at,'epoch'::timestamptz)").fetchall()
        return users,pending
    async def run(self):
        while not self.closing:
            if self.lease is not None:
                try:await asyncio.to_thread(self.lease.execute,'SELECT 1')
                except Exception as error:
                    self.error=True
                    self.last_error_type=type(error).__name__
                    logging.getLogger(__name__).warning('Scheduler lease probe failed (%s)',self.last_error_type)
                    await self.shutdown()
                    return
            try:
                if maintenance():
                    self.last_tick=time.monotonic();self.error=False;self.last_error_type=None
                    await asyncio.sleep(2);continue
                users,pending=await asyncio.to_thread(self._poll_central)
                active={user['id'] for user in users}
                for owner in list(self.workspaces):
                    if owner not in active:
                        task=self.sync_tasks.pop(owner,None)
                        if task:task.cancel()
                        try:await self.workspaces.pop(owner).scheduler.shutdown()
                        except Exception as error:logging.getLogger(__name__).warning('Workspace %s cleanup failed (%s)',owner,type(error).__name__)
                ready={}
                pilot=await asyncio.to_thread(queue_pilot_owners)
                if users:
                    offset=self.owner_cursor%len(users)
                    users=users[offset:]+users[:offset]
                    self.owner_cursor=offset+1
                for user in users:
                    try:
                        workspace=self.get(user['id'])
                        workspace.scheduler.split_waits=str(user['id']) in pilot
                        workspace.scheduler.tick();ready[user['id']]=workspace
                    except Exception as error:logging.getLogger(__name__).warning('Workspace %s tick failed (%s)',user['id'],type(error).__name__)
                    # A full pass over twenty backlogged owners may exceed the
                    # readiness interval while still making steady progress.
                    self.last_tick=time.monotonic()
                    await asyncio.sleep(0)
                if time.monotonic()>=self.next_auto_check:
                    self.next_auto_check=time.monotonic()+60
                    await asyncio.to_thread(enqueue_due,central,ready)
                for request in pending:
                    owner=request['user_id'];task=self.sync_tasks.get(owner)
                    if owner not in ready:continue
                    if task is None or task.done():
                        if task is not None and not task.cancelled():task.exception()
                        self.sync_tasks[owner]=asyncio.create_task(self.sync(ready[owner],request['requested_at']))
                self.last_tick=time.monotonic();self.error=False;self.last_error_type=None
            except Exception as error:
                self.error=True;self.last_error_type=type(error).__name__
                logging.getLogger(__name__).warning('Scheduler registry iteration failed (%s)',self.last_error_type)
            await asyncio.sleep(2)
    async def shutdown(self):
        self.closing=True
        for task in self.sync_tasks.values():task.cancel()
        await asyncio.gather(*self.sync_tasks.values(),return_exceptions=True)
        await asyncio.gather(*(w.scheduler.shutdown() for w in self.workspaces.values()),return_exceptions=True)


registry=Registry()


@asynccontextmanager
async def lifespan(app):
    if len(os.environ.get('PM_INTERNAL_KEY',''))<48:raise RuntimeError('Configure PM_INTERNAL_KEY')
    retention_days()
    if os.environ.get("PM_IMAGE_DIR"):assert_directory(os.environ["PM_IMAGE_DIR"])
    if os.environ.get('PM_VIDEO_DIR'):assert_directory(os.environ['PM_VIDEO_DIR'])
    lease=central_lease();lease.autocommit=True
    if not lease.execute('SELECT pg_try_advisory_lock(80218021) AS locked').fetchone()['locked']:
        lease.close();raise RuntimeError('Another PageManager v2 worker already owns the scheduler')
    registry.lease=lease
    with central() as db:db.execute("UPDATE public.pm_sync_requests SET status='pending',started_at=NULL WHERE status='running' AND requested_at>COALESCE(processed_at,'epoch'::timestamptz)")
    task=asyncio.create_task(registry.run())
    cleanup=asyncio.create_task(retention_loop(central))
    image_cleanup=asyncio.create_task(image_retention_loop())
    try:yield
    finally:
        image_cleanup.cancel()
        with suppress(asyncio.CancelledError):await image_cleanup
        cleanup.cancel()
        with suppress(asyncio.CancelledError):await cleanup
        await registry.shutdown();task.cancel()
        with suppress(asyncio.CancelledError):await task
        lease.close()
        close_pools()


app=FastAPI(title='PageManager v2 private worker',lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)


def _active_user(owner):
    with central() as db:
        return db.execute('SELECT id FROM public.pm_users WHERE id=%s AND active=TRUE',(owner,)).fetchone()


@app.middleware('http')
async def authenticate(request,call_next):
    supplied=request.headers.get('x-pm-internal','')
    if not secrets.compare_digest(supplied,os.environ.get('PM_INTERNAL_KEY','!')):
        return JSONResponse({'detail':'Không được phép.'},status_code=401)
    if request.url.path=='/health':return await call_next(request)
    if maintenance() and request.method not in ('GET','HEAD','OPTIONS'):
        return JSONResponse({'detail':'Đang chuyển kho video. Vui lòng thử lại sau ít phút.','code':'video_maintenance'},status_code=503,headers={'Retry-After':'60'})
    try:
        owner=request.headers.get('x-pm-workspace','')
        if str(UUID(owner))!=owner:raise ValueError()
        user=await asyncio.to_thread(_active_user,owner)
        if not user:return JSONResponse({'detail':'Tài khoản đã bị khóa.'},status_code=403)
        request.state.workspace=registry.get(owner)
    except (ValueError,KeyError):return JSONResponse({'detail':'Kho không hợp lệ.'},status_code=403)
    return await call_next(request)


@app.exception_handler(AppError)
async def app_error(_,error):
    return JSONResponse({'detail':error.detail,'code':error.code},status_code=error.status_code,
                        headers={'Retry-After':'5'} if error.code=='video_upload_busy' else None)


@app.exception_handler(UploadTimedOut)
async def upload_timeout(_,error):
    return JSONResponse({'detail':str(error),'code':'video_upload_timeout'},status_code=408)


@app.exception_handler(RequestValidationError)
async def invalid(_,error):return JSONResponse({'detail':'Dữ liệu nhập không hợp lệ.','code':'invalid_input','fields':[list(e['loc']) for e in error.errors()]},status_code=422)


@app.exception_handler(ReelAssetError)
async def invalid_video(_,error):
    return JSONResponse({'detail':str(error),'code':'invalid_video'},status_code=413 if isinstance(error,ReelAssetTooLarge) else 422)


@app.exception_handler(Exception)
async def internal_error(_,error):return JSONResponse({'detail':'Chưa hoàn tất thao tác. Dữ liệu đã lưu được giữ nguyên.','code':'internal_error'},status_code=500)


def ws(request):return request.state.workspace


async def report(workspace,query,*args,**kwargs):
    # Keep slow cross-library reports off the event loop and leave executor
    # capacity for upload streams, authorization and scheduling.
    async with workspace.report_slots:
        return await asyncio.to_thread(query,*args,**kwargs)


@app.get('/health')
async def health():
    age=max(0,time.monotonic()-registry.last_tick)
    healthy=not registry.error and age<15
    return JSONResponse({'ok':healthy,'workspaces':len(registry.workspaces),'registry_error':registry.error,
                         'tick_age_seconds':round(age,3),'last_error_type':registry.last_error_type},status_code=200 if healthy else 503)


@app.get('/api/connections')
async def connections(request:Request,limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),search:str=Query('',max_length=200)):
    return ws(request).manager.connections(limit=limit,offset=offset,search=search)


@app.post('/api/connections',status_code=201)
async def connection_create(request:Request,body:ConnectionInput):
    if body.token_type!='system_user':raise AppError('Kho mới sử dụng token System User.','system_user_required',422)
    return {'connection':ws(request).manager.save_connection(body)}


@app.put('/api/connections/{cid}')
async def connection_update(request:Request,cid:int,body:ConnectionUpdate):
    if body.token_type!='system_user':raise AppError('Chọn token System User.','system_user_required',422)
    return {'connection':ws(request).manager.save_connection(body,cid)}


@app.post('/api/connections/{cid}/check')
async def check(request:Request,cid:int):return await ws(request).manager.check(cid)


@app.post('/api/connections/{cid}/sync')
async def sync(request:Request,cid:int):return await ws(request).manager.sync(cid)


class Revision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    revision:int=Field(gt=0)


@app.post('/api/connections/{cid}/disconnect')
async def disconnect(request:Request,cid:int,body:Revision):return ws(request).manager.disconnect(cid,body.revision)


@app.delete('/api/connections/{cid}')
async def delete_connection(request:Request,cid:int,body:Revision):
    return ws(request).manager.disconnect(cid,body.revision)


@app.get('/api/pages')
async def pages(request:Request,limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),search:str=Query('',max_length=200),status:str='',connection_id:int|None=None,removed:bool=False,sort:str='views_desc',information_status:str=''):
    workspace=ws(request)
    return await report(workspace,ranked_pages,workspace,limit,offset,search,connection_id,removed,sort,status,information_status)


@app.get('/api/pages/{pid}')
async def page(request:Request,pid:str):return ws(request).manager.page(pid)


@app.get('/api/pages/{pid}/avatar')
async def avatar(request:Request,pid:str):
    try:return Response(await ws(request).avatars.get(pid),media_type='image/png')
    except AvatarUnavailable:raise HTTPException(404,'Chưa có ảnh đại diện.') from None


@app.post('/api/pages/{pid}/refresh')
async def page_refresh(request:Request,pid:str,body:PageRefresh):return await ws(request).manager.refresh(pid,body)


class PageManage(Revision):
    information_status:str|None=None
    removed:bool|None=None


@app.patch('/api/pages/{pid}')
async def page_manage(request:Request,pid:str,body:PageManage):
    if body.information_status not in (None,'updated','not_updated','automatic'):raise AppError('Tình trạng không hợp lệ.','invalid_input',422)
    return ws(request).manager.manage_page(pid,body.revision,information_status=body.information_status,removed=body.removed)


@app.post('/api/pages/{pid}/edit-options')
async def edit_options(request:Request,pid:str,body:PageEditSource):return await ws(request).manager.edit_options(pid,body)


@app.post('/api/pages/{pid}/edit')
async def edit_page(request:Request,pid:str,body:PageEdit):
    ensure_meta_writes_allowed()
    return await ws(request).manager.edit_page(pid,body)


@app.get('/api/overview')
async def overview(request:Request):
    workspace=ws(request)
    summary=await asyncio.to_thread(workspace.manager.overview)
    return {**summary,'analytics':await report(workspace,workspace.analytics.list,limit=5),'scheduler':workspace.scheduler.status(),'sync':await sync_status(workspace.owner)}


def _sync_status(owner):
    with central() as db:row=db.execute('SELECT requested_at,started_at,finished_at,status,message,refreshed,unavailable,next_auto_at,reason FROM public.pm_sync_requests WHERE user_id=%s',(owner,)).fetchone()
    return (row or {'status':'never','refreshed':0,'unavailable':0})|{'interval_hours':interval_hours()}


async def sync_status(owner):return await asyncio.to_thread(_sync_status,owner)


@app.get('/api/analytics')
async def analytics(request:Request,limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),search:str=Query('',max_length=200),sort:str='views_desc',band:str='all'):
    workspace=ws(request)
    return {**await report(workspace,workspace.analytics.list,limit,offset,search,sort,band),'sync':await sync_status(workspace.owner)}


def _request_manual_sync(owner):
    with central() as db:
        return db.execute("SELECT pm_request_sync(%s,'manual',%s) queued",(owner,interval_hours())).fetchone()['queued']


@app.post('/api/analytics/sync',status_code=202)
async def analytics_sync(request:Request):
    owner=ws(request).owner
    queued=await asyncio.to_thread(_request_manual_sync,owner)
    return {'accepted':True,'queued':queued,'sync':await sync_status(owner)}


@app.get('/api/analytics/sync')
async def analytics_sync_status(request:Request):return {'sync':await sync_status(ws(request).owner)}


@app.get('/api/analytics/{video_id}/history')
async def metric_history(request:Request,video_id:str,days:int=Query(30,ge=1,le=90)):
    if not ID.fullmatch(video_id):raise AppError('Video ID không hợp lệ.','invalid_video_id',422)
    store=ws(request).manager.store
    cutoff=(datetime.now(timezone.utc)-timedelta(days=days)).isoformat()
    with store.connect() as db:
        target=db.execute('SELECT r.video_id FROM tracked_reels r JOIN pages p ON p.id=r.page_id WHERE r.video_id=? AND p.removed_at IS NULL',(video_id,)).fetchone()
        if not target:raise AppError('Không có nội dung này trong kho.','not_found',404)
        rows=[dict(row) for row in db.execute('''SELECT observed_at,views,comments,shares,status FROM (
            SELECT * FROM reel_metric_snapshots WHERE video_id=? AND observed_at>=? ORDER BY id DESC LIMIT 500
            ) samples ORDER BY id ASC''',(video_id,cutoff))]
    return {'items':rows,'days':days,'limit':500,'view_definition':'Lượt phát gồm phát lại'}


@app.get('/api/reels/config')
async def config(request:Request):
    scheduler = ws(request).scheduler
    return {**scheduler.status(),'max_video_bytes':MAX_VIDEO_BYTES,'max_parallel':scheduler.capacity.limit,'default_timezone':'America/Los_Angeles','retention_days':retention_days(),'protect_pending_jobs':True}


@app.get('/api/reels/assets')
async def assets(request:Request,limit:int=Query(24,ge=1,le=100),offset:int=Query(0,ge=0),search:str=Query('',max_length=200)):
    return await asyncio.to_thread(ws(request).assets.page,limit,offset,search)


@app.post('/api/page-images',status_code=201)
async def upload_page_image(request:Request):
    length=request.headers.get('content-length')
    try:length=int(length) if length else None
    except ValueError:raise AppError('Dung lượng ảnh không hợp lệ.','invalid_image_size',422) from None
    return {'image':await ws(request).images.ingest(request.stream(),request.headers.get('content-type'),length)}


@app.post('/api/reels/assets',status_code=201)
async def upload(request:Request):
    if request.headers.get('content-type')!='application/octet-stream':raise AppError('Chọn tệp video.','invalid_video',415)
    name=request.headers.get('x-filename','')
    if len(name)>1500:raise AppError('Tên video quá dài.','invalid_video',422)
    length=request.headers.get('content-length')
    try:length=int(length) if length else None
    except ValueError:raise AppError('Dung lượng không hợp lệ.','invalid_input',422) from None
    if length is not None:
        if length<=0:raise ReelAssetError('Kích thước video không hợp lệ.')
        if length>MAX_VIDEO_BYTES:raise ReelAssetTooLarge('Video vượt quá giới hạn dung lượng được phép.')
    workspace=ws(request)
    async with registry.video_uploads.admit(workspace.owner,length or MAX_VIDEO_BYTES):
        if maintenance():
            raise AppError('Đang bảo trì kho video. Thử lại sau.','video_maintenance',503)
        # Only the quota check is serialized. Reservations include uploads whose
        # bodies are still arriving, including streams with no declared length.
        async with workspace.lock:
            used=await asyncio.to_thread(workspace.assets.used_bytes)
            if used+registry.video_uploads.reserved(workspace.owner)>int(os.environ.get('PM_QUOTA_BYTES',20*1024**3)):
                raise AppError('Kho video đã đạt giới hạn dung lượng.','quota_exceeded',413)
        return {'asset':await workspace.assets.ingest(receiving(request.stream(),workspace.owner),unquote(name,errors='strict'),content_length=length)}


@app.get('/api/reels/assets/{asset_id}/video')
async def preview(request:Request,asset_id:str):
    try:row=await asyncio.to_thread(ws(request).assets.resolve,asset_id)
    except (AppError,ValueError,OSError):raise HTTPException(404,'Không có video trong kho này.') from None
    return FileResponse(row['path'],media_type=row['mime'],filename=row['name'],content_disposition_type='inline')


@app.get('/api/reels/groups')
async def reel_groups(request:Request,limit:int=Query(12,ge=1,le=100),offset:int=Query(0,ge=0),calendar:str='',status:str=Query('all',pattern='^(all|pending|completed|attention|cancelled)$'),search:str=Query('',max_length=200)):
    return await report(ws(request),calendar_groups,ws(request),limit,offset,calendar,status,search)


@app.get('/api/reels')
async def reels(request:Request,limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),search:str=Query('',max_length=200),status:str='all',calendar:str='',sort:str='recent',page_id:str|None=None,connection_id:int|None=None,date_from:str='',date_to:str=''):
    workspace=ws(request)
    result=await asyncio.to_thread(workspace.manager.store.reel_job_page,limit,offset,search,status,calendar=calendar,sort=sort,page_id=page_id,connection_id=connection_id,date_from=date_from,date_to=date_to)
    return {'jobs':[workspace.scheduler.public(row)|{'asset':workspace.assets.public(result['assets'][row['asset_id']]) if row['asset_id'] in result['assets'] else None} for row in result['rows']],**{key:result[key] for key in ('total','limit','offset')},'scheduler':workspace.scheduler.status()}


class ImmediateReel(BaseModel):
    model_config=ConfigDict(extra='forbid')
    request_id:UUID
    page_id:str=Field(pattern=r'^[0-9]{1,32}$')
    connection_id:int=Field(gt=0)
    asset_id:str=Field(pattern=r'^[a-f0-9]{32}$')
    caption:str=Field(default='',max_length=2200)
    timezone:str=Field(default='America/Los_Angeles',max_length=100)
    approval_policy:None=None


@app.post('/api/reels/now',status_code=201)
async def publish_now(request:Request,body:ImmediateReel):
    from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
    previous=ws(request).manager.store.reel_job_by_request(body.request_id)
    try:
        instant=datetime.fromisoformat(previous['scheduled_at']) if previous else datetime.now(timezone.utc)+timedelta(seconds=3)
        local=instant.astimezone(ZoneInfo(body.timezone))
    except (ValueError,ZoneInfoNotFoundError):raise AppError('Múi giờ không hợp lệ.','invalid_timezone',422) from None
    data=body.model_dump(mode='json')|{'scheduled_local':local.replace(tzinfo=None).isoformat(timespec='seconds'),'fold':local.fold}
    return await create_reel(request,TokenReelInput.model_validate(data))


@app.get('/api/reels/{job_id}')
async def reel(request:Request,job_id:int):return {'job':ws(request).scheduler.public(ws(request).manager.store.reel_job(job_id))}


from .amend import AmendReel,amend
@app.patch('/api/reels/{job_id}')
async def amend_reel(request:Request,job_id:int,body:AmendReel):
    ensure_meta_writes_allowed()
    return amend(ws(request),job_id,body)


@app.post('/api/reels',status_code=201)
async def create_reel(request:Request,body:TokenReelInput):
    ensure_meta_writes_allowed()
    workspace=ws(request);store=workspace.manager.store
    previous=store.reel_job_by_request(body.request_id);instant=datetime.now(timezone.utc)
    if body.publish_mode!='scheduled':raise AppError('V2 hỗ trợ đăng ngay hoặc đặt lịch có thời điểm cụ thể.','invalid_publish_mode',422)
    schedule=body.schedule()
    if not previous and datetime.fromisoformat(schedule['scheduled_at'])<=instant:raise AppError('Chọn thời gian đăng trong tương lai.','schedule_in_past',422)
    source=store.source(body.page_id,body.connection_id);page,_=store.page(body.page_id)
    asset=store.reel_asset(body.asset_id) if previous else await asyncio.to_thread(workspace.assets.for_schedule,body.asset_id)
    values={**body.model_dump(mode='json'),**schedule,'page_name':page['name'],'connection_label':source['label'],'token_revision':source['token_revision'],'asset_name':asset['name']}
    with nullcontext() if previous else workspace.assets.pin(asset):
        row,replayed=store.reel_create(values)
    return {'job':workspace.scheduler.public(row),'replayed':replayed}


@app.post('/api/reels/{job_id}/{action}')
async def reel_action(request:Request,job_id:int,action:str):
    ensure_meta_writes_allowed()
    if action not in ('cancel','resume','verify'):raise HTTPException(404)
    return {'job':await getattr(ws(request).scheduler,action)(job_id)}


@app.get('/api/events')
async def events(request:Request,limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0)):
    store=ws(request).manager.store
    return {'items':store.events(limit,offset),'total':store.event_count(),'limit':limit,'offset':offset}


@app.get('/api/stream')
async def stream(request:Request):
    async def generate():
        for _ in range(12):
            if await request.is_disconnected():break
            workspace=ws(request)
            data={'scheduler':workspace.scheduler.status(),'sync':await sync_status(workspace.owner)}
            yield 'event: status\ndata: '+json.dumps(data,default=str)+'\n\n'
            await asyncio.sleep(5)
    return StreamingResponse(generate(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})


from .mcp import install as install_mcp
install_mcp(app,ws,create_reel,reel_action)
