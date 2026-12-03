"""Durable token-only Page Reel schedules, independent of Chrome sessions."""
import asyncio
import time
import json
import os
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime,timedelta,timezone

from .errors import AppError
from .graph import GraphError,GraphMutationUncertain,graph_error_status
from .reel_graph import ReelGraphClient
from .reel_telemetry import ReelTelemetry
from .publication_approvals import token_binding


ATTEMPTS=('start_attempted','upload_attempted','finish_attempted')
ACTIVE={'starting','uploading','processing','publishing','verifying'}
PAUSED={'needs_user','needs_review'}
RESUMING={'resume_meta','resume_manual'}


class ReelSlots(asyncio.BoundedSemaphore):
    def __init__(self, limit):
        super().__init__(limit)
        self.limit = limit
        self.in_use = 0

    async def acquire(self):
        await super().acquire()
        self.in_use += 1
        return True

    def release(self):
        super().release()
        self.in_use -= 1


class TokenReelScheduler:
    telemetry_owner = None
    OWNER_SEND_LIMIT = 2
    POLL_ATTEMPTS=60
    POLL_SECONDS=5

    def __init__(self,manager,assets,graph_factory=None,clock=None,monotonic=None):
        self.manager,self.store,self.assets=manager,manager.store,assets
        self.graph_factory=graph_factory or (lambda:ReelGraphClient(manager.version))
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.jobs={};self.page_jobs={};self.connection_jobs={};self.cancelling=set()
        self.owner_send_slots = asyncio.BoundedSemaphore(self.OWNER_SEND_LIMIT)
        self.capacity = ReelSlots(self.OWNER_SEND_LIMIT)
        self.closing=False;self.started=False;self.last_error=None
        self.split_waits=False
        self.waiting_meta=set()
        self.meta_wait_seconds={
            'processing':int(os.environ.get('PM_REEL_PROCESSING_WAIT_SECONDS','1800')),
            'publication':int(os.environ.get('PM_REEL_PUBLICATION_WAIT_SECONDS','1800')),
        }
        if min(self.meta_wait_seconds.values())<=0:
            raise ValueError('Meta wait deadlines must be positive seconds')
        self.poll_slots=ReelSlots(4)
        self._recover()
        self.approvals=getattr(self.store,'publication_approvals',None)
        self._approval_cursor=0
        self.monotonic=monotonic or time.monotonic
        self._last_tick=None

    def _recover(self):
        self.store.reel_recover()

    def _has_room(self):
        if self.split_waits:
            # At most two send contenders per owner; parked jobs have their own bound.
            return len(self.jobs) < 12 and len(self.jobs.keys() - self.waiting_meta) < self.OWNER_SEND_LIMIT
        return len(self.jobs) < self.OWNER_SEND_LIMIT

    @asynccontextmanager
    async def _send_slot(self,row):
        async with self.manager._page_lock(row['page_id']), self.manager._lock(row['connection_id']), self.owner_send_slots:
            # Measure only contention for the worker-wide permit, including a split finish.
            started = time.perf_counter_ns()
            async with self.capacity:
                elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
                if self.telemetry_owner:
                    self._job_telemetry(row).send_wait(elapsed_ms)
                yield

    def _due(self):
        return self.store.reel_due(self._now())

    def _now(self):return self.clock().astimezone(timezone.utc).isoformat()

    def status(self):
        age=None if self._last_tick is None else max(0,self.monotonic()-self._last_tick)
        running=self.started and not self.closing and age is not None and age<=10
        return {'scheduler_running':running,'scheduler_healthy':running and self.last_error is None,
                'last_tick_seconds_ago':None if age is None else round(age,3),'active_count':len(self.jobs),
                **({'error':self.last_error} if self.last_error else {})}

    def public(self,row):
        values={key:row.get(key) for key in ('id','request_id','page_id','page_name','connection_id','connection_label','asset_id','asset_name','caption','scheduled_at','scheduled_local','timezone','fold','status','step','message','video_id','published_url','created_at','updated_at','started_at','finished_at','archived_at')}
        if row.get('publish_mode')=='on_approval':values.update(publish_mode='on_approval',approve_by=row.get('approve_by'))
        if row.get('review_batch') is not None:values['review_batch']=row['review_batch']
        if row.get('approval_policy') is not None:values['approval_policy']=row['approval_policy']
        checkpoint=row['checkpoint'];busy=row['id'] in self.jobs or row['id'] in self.cancelling
        available=not row.get('archived_at') and row['status'] not in ('completed','cancelled') and not busy
        unacknowledged=any(checkpoint.get(phase+'_attempted') and not checkpoint.get(phase+'_ack') for phase in ('start','upload','finish'))
        eligible=self.store.posting_eligibility(row['page_id'])['can_publish']
        values.update(publish_attempted=bool(checkpoint.get('finish_attempted')),
                      posting_eligible=eligible,
                      can_cancel=not row.get('archived_at') and row['status'] not in ('completed','cancelled') and row['id'] not in self.cancelling,
                      can_resume=eligible and available and row['status'] in PAUSED and not unacknowledged and not checkpoint.get('uncertain') and not checkpoint.get('finish_attempted') and not checkpoint.get('cancel_requested'),
                      can_verify=available and row['status'] in PAUSED and bool(row.get('video_id')))
        values['publication_approval']=self._approval(row)
        if not self._read_only(row) and not values['publication_approval']['can_publish']:values['can_resume']=False
        return values

    def list(self):return {'items':[self.public(row) for row in self.store.reel_jobs() if not row.get('archived_at')]}

    def _source(self,row):return self.manager._edit_source(row['page_id'],row['connection_id'],row['token_revision'])

    def _approval(self,row,*,create=False):
        try:
            approvals=self.approvals or getattr(self.store,'publication_approvals',None)
            if approvals is None:
                if row.get('approval_policy') is not None or row.get('publish_mode')=='on_approval' or row.get('review_batch') is not None:raise ValueError()
                with self.store.connect() as db:
                    exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publication_approval_settings'").fetchone()
                    if exists and db.execute('SELECT required FROM publication_approval_settings WHERE id=1').fetchone()[0]:raise ValueError()
                return {'required':False,'can_publish':True,'state':'not_required','reason':None,'request_id':None,'binding_hash':None,'approve_by':None,'publish_window_end':None}
            binding=token_binding(row,self.store.reel_asset(row['asset_id']))
            return (approvals.ensure if create else approvals.verdict)(binding)
        except Exception:
            return {'required':True,'can_publish':False,'state':'unavailable','reason':'publication_approval_unavailable','request_id':None,'binding_hash':None,'approve_by':None,'publish_window_end':None}

    def _require_approval(self,row):
        verdict=self._approval(row)
        if not verdict['can_publish']:raise AppError('Lịch chưa có duyệt hợp lệ cho đúng nội dung và giờ đăng.',verdict['reason'],409)

    def _backfill_approvals(self):
        candidates=[row for row in self.store.reel_jobs() if row['status']=='scheduled' and not row.get('archived_at')
                    and not any(row['checkpoint'].get(key) for key in ATTEMPTS)
                    and (row['scheduled_at']>self._now() or row.get('publish_mode')=='on_approval' or row.get('approval_policy')=='remind_until_decision_v1')]
        candidates.sort(key=lambda row:row['id'])
        ordered=[row for row in candidates if row['id']>self._approval_cursor]+[row for row in candidates if row['id']<=self._approval_cursor]
        for row in ordered[:100]:self._approval(row,create=True);self._approval_cursor=row['id']

    def _guard(self,job_id,*,verification=False):
        row=self.store.reel_job(job_id)
        if self.closing or row['id'] in self.cancelling or row['checkpoint'].get('cancel_requested') and not verification or row.get('archived_at'):raise asyncio.CancelledError()
        self._source(row)
        if not verification:
            self.store.ensure_posting_ready(row['page_id']);self._require_approval(row)
        return row

    @staticmethod
    def _read_only(row):
        checkpoint=row['checkpoint']
        return bool(row['step']=='resume_manual' or checkpoint.get('uncertain') or checkpoint.get('finish_attempted') or any(
            checkpoint.get(phase+'_attempted') and not checkpoint.get(phase+'_ack') for phase in ('start','upload')))

    def _pause(self,job_id,message,*,uncertain=False):
        return self.store.reel_checkpoint(job_id,{'uncertain':True} if uncertain else {},status='needs_review',step='review',message=message,finished_at=None)

    def tick(self):
        if self.closing:return
        self.started=True
        self._last_tick=self.monotonic()
        try:
            self._backfill_approvals()
            for row in self._due() if self._has_room() else ():
                if not self._has_room():break
                if row['id'] in self.jobs or row['id'] in self.cancelling:continue
                verdict=self._approval(row)
                if not self._read_only(row) and not verdict['can_publish']:
                    if row.get('publish_mode')=='on_approval' and verdict.get('reason')=='publication_approval_expired':
                        self.store.reel_update(row['id'],status='needs_user',step='approval_expired',message='Đã qua hạn duyệt đăng ngay; giữ video, không tự đăng muộn hoặc tạo lại yêu cầu duyệt.')
                    elif row['step']!='approval':
                        message='Video sẵn sàng; sẽ đăng ngay sau khi bạn duyệt.' if row.get('publish_mode')=='on_approval' else 'Đến giờ đăng; đang giữ lịch để chờ duyệt đúng nội dung và giờ đăng.'
                        self.store.reel_update(row['id'],step='approval',message=message)
                    continue
                if row['page_id'] in self.page_jobs or row['connection_id'] in self.connection_jobs or self.manager._page_lock(row['page_id']).locked() or self.manager._lock(row['connection_id']).locked():
                    if row['step']!='waiting_page' and row['step'] not in RESUMING:self.store.reel_update(row['id'],step='waiting_page',message='Đến giờ đăng; đang chờ Page hoặc nguồn token hoàn tất thao tác khác.')
                    continue
                try:
                    self._source(row)
                    if not self._read_only(row):self.store.ensure_posting_ready(row['page_id'])
                except AppError as error:
                    if error.code=='page_information_required':
                        self.store.reel_update(row['id'],status='needs_user',step='page_information',message=error.detail);continue
                    self.store.reel_update(row['id'],status='needs_user',step='source',message='Nguồn token hoặc quyền Page đã thay đổi. Kiểm tra kết nối; không tự chọn token khác.');continue
                self._spawn(row)
            self.last_error=None
        except Exception:self.last_error='Bộ lập lịch token chưa đọc được tiến độ. Lịch đã lưu được giữ để kiểm tra lại.'

    def _spawn(self,row,*,verify_only=False):
        jid=row['id'];pid=row['page_id'];cid=row['connection_id']
        self.page_jobs[pid]=jid;self.connection_jobs[cid]=jid
        coroutine=None
        try:
            self.store.reel_update(jid,status='verifying' if verify_only else 'starting',step=row['step'] if row.get('step') in RESUMING else ('verifying' if verify_only else 'starting'),
                                   message='Đang kiểm tra trạng thái Meta; không gửi lại video hoặc lệnh đăng.' if verify_only else 'Đến giờ đăng; đang xác nhận đúng Page và video đã chọn.',started_at=row.get('started_at') or self._now(),finished_at=None)
            coroutine=self._run(jid,verify_only=verify_only)
            task=asyncio.create_task(coroutine);self.jobs[jid]=task
        except Exception:
            if coroutine:coroutine.close()
            if self.page_jobs.get(pid)==jid:self.page_jobs.pop(pid,None)
            if self.connection_jobs.get(cid)==jid:self.connection_jobs.pop(cid,None)
            raise
        def done(completed):
            if self.jobs.get(jid) is completed:self.jobs.pop(jid,None)
            if self.page_jobs.get(pid)==jid:self.page_jobs.pop(pid,None)
            if self.connection_jobs.get(cid)==jid:self.connection_jobs.pop(cid,None)
            if not completed.cancelled():completed.exception()
        task.add_done_callback(done)

    async def _wait(self,seconds=None):
        await asyncio.sleep(self.POLL_SECONDS if seconds is None else seconds)

    @asynccontextmanager
    async def _meta_wait(self,job_id,split):
        if split:
            row=self.store.reel_job(job_id)
            for reservations,key in ((self.page_jobs,row['page_id']), (self.connection_jobs,row['connection_id'])):
                if reservations.get(key)==job_id:
                    reservations.pop(key)
            self.waiting_meta.add(job_id)
        try:
            yield
        finally:
            self.waiting_meta.discard(job_id)

    def _begin_wait(self,job_id,phase,status,message,*,new_manual=False):
        if job_id not in self.waiting_meta:
            self.store.reel_update(job_id,status=status,step=status,message=message)
            return
        # Save the first clock anchor and the recoverable step in one transaction.
        # Use the same writer lock as Store.reel_checkpoint to preserve concurrent intents.
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT checkpoint FROM reel_jobs WHERE id=? AND archived_at IS NULL AND status NOT IN ('completed','cancelled')",(job_id,)).fetchone()
            if not row:
                raise asyncio.CancelledError()
            cp=json.loads(row['checkpoint'])
            now=self._now()
            anchors=cp.setdefault('meta_wait_started_at',{})
            if new_manual:
                anchors['publication_manual']=now
            else:
                anchors.setdefault(phase,now)
            db.execute('UPDATE reel_jobs SET checkpoint=?,status=?,step=?,message=?,updated_at=? WHERE id=?',
                       (json.dumps(cp,separators=(',',':')),status,'meta_'+phase,message,now,job_id))

    async def _probe(self,job_id,graph,token,published):
        row=self._guard(job_id,verification=published)
        telemetry=getattr(graph,'telemetry',None) if published else None
        try:
            data=await graph.reel_status(token,row['page_id'],row['video_id'])
        except GraphError as error:
            if telemetry:
                telemetry.publication_probe(self._get_outcome(error),error)
            raise
        finally:
            self._guard(job_id,verification=published)
        outcome='pending'
        if data.get('video_id')!=row['video_id']:
            outcome='video_id_mismatch'
        elif data.get('owner_conflict'):
            outcome='owner_conflict'
        elif data.get('failed'):
            outcome='provider_failed'
        elif data.get('published') and data.get('owner_matches') and data.get('published_url'):
            outcome='published'
        if telemetry:
            telemetry.publication_probe(outcome)
        if outcome in ('video_id_mismatch','owner_conflict','provider_failed'):
            raise AppError('Meta chưa xử lý được video của đúng Page đã chọn. Kiểm tra trạng thái trên Page.','reel_'+outcome,409)
        if outcome=='published':
            return data
        # A bound, unpublished upload may omit its owner. Final proof may not.
        if not published and data.get('upload_complete'):
            return data
        return None

    @staticmethod
    def _get_outcome(error):
        code=int(error.code) if error.code is not None else None
        # Provider permission/token codes take precedence over retry hints and HTTP status.
        if code is not None and (code==3 or 200<=code<=299 or
                                 graph_error_status({'code':code},200) in ('invalid','permission_limited')):
            return 'get_error'
        if error.status=='rate_limited':
            return 'rate_limited'
        if error.reason in ('timeout','network','video_id_mismatch'):
            return error.reason
        if code in (1,2) or error.provider_transient:
            return 'provider_transient'
        if error.status=='error' and error.http_status is not None and 500<=error.http_status<=599:
            return 'server_error'
        return 'get_error'

    async def _poll(self,job_id,graph,token,*,published,manual=False):
        checkpoint=self.store.reel_job(job_id)['checkpoint']
        acknowledged=checkpoint.get('finish_ack' if published else 'upload_ack') is True
        if job_id in self.waiting_meta or acknowledged:
            return await self._poll_until_deadline(job_id,graph,token,published,manual,acknowledged)
        for index in range(self.POLL_ATTEMPTS):
            data=await self._probe(job_id,graph,token,published)
            if data is not None:
                return data
            if index+1<self.POLL_ATTEMPTS:
                await self._wait()
        return None

    async def _poll_until_deadline(self,job_id,graph,token,published,manual,acknowledged):
        phase='publication' if published else 'processing'
        cp=self.store.reel_job(job_id)['checkpoint']
        split=job_id in self.waiting_meta
        if split:
            started=datetime.fromisoformat(cp['meta_wait_started_at']['publication_manual' if manual else phase])
            budget=self.meta_wait_seconds[phase]
        else:
            started=self.clock()
            budget=self.POLL_ATTEMPTS*self.POLL_SECONDS
        deadline=started+timedelta(seconds=budget)
        local_end=self.monotonic()+max(0,(deadline-self.clock()).total_seconds())
        def remaining():
            return min((deadline-self.clock()).total_seconds(),local_end-self.monotonic())

        delays=(5,10,15,30,60)
        elapsed=(self.clock()-started).total_seconds()
        index=sum(elapsed>=t for t in (5,15,30,60))
        previous_failed=False
        probes=0
        while True:
            # A queued GET becomes the final probe if the deadline passes before
            # admission. Never cancel it at the deadline and enqueue a second GET.
            async with self.poll_slots if split else nullcontext():
                probes+=1
                last_probe=remaining()<=0 or (not split and probes>=self.POLL_ATTEMPTS)
                try:
                    data=await self._probe(job_id,graph,token,published)
                except GraphError as exc:
                    outcome=self._get_outcome(exc)
                    if outcome=='rate_limited':
                        index=len(delays)-1
                    elif not acknowledged or outcome not in ('server_error','provider_transient','timeout','network'):
                        raise
                    previous_failed=False
                    data=None
                except AppError as exc:
                    if not (published and acknowledged) or exc.code!='reel_provider_failed' or previous_failed:
                        raise
                    previous_failed=True
                    data=None
                else:
                    previous_failed=False
                    if not split:
                        index=0
            if data is not None:
                return data
            budget=remaining()
            if last_probe or budget<=0:
                return None
            await self._wait(min(delays[index],budget))
            index=min(index+1,len(delays)-1)

    async def _verify(self,job_id,graph,token,*,manual=False,new_manual=False):
        row=self.store.reel_job(job_id)
        if not row.get('video_id'):
            self._pause(job_id,'Chưa có mã video từ Meta. Không tạo phiên hoặc gửi lại bước chưa rõ kết quả.');return
        self._begin_wait(job_id,'publication_manual' if manual else 'publication','verifying',
                         'Đang kiểm tra trạng thái xuất bản của đúng video; không bấm đăng lại.',new_manual=new_manual)
        proof=await self._poll(job_id,graph,token,published=True,manual=manual)
        if proof:
            self._complete(job_id,proof)
        else:self._pause(job_id,'Chưa có xác nhận xuất bản từ Meta. Chỉ kiểm tra lại trạng thái; không tự gửi lại lệnh đăng.')

    def _complete(self,job_id,proof):
        self.store.reel_update(job_id,status='completed',step='completed',message='Meta xác nhận Reel đã xuất bản trên đúng Page.',published_url=proof['published_url'],finished_at=self._now())

    async def _send_video(self,job_id,graph,token):
        row=self._guard(job_id)
        asset=await asyncio.to_thread(self.assets.resolve,row['asset_id'])
        binding={'asset_sha256':asset['sha256'],'asset_size':asset['size'],'page_id':row['page_id']}
        row=self.store.reel_checkpoint(job_id,binding);self._guard(job_id)
        if not row['checkpoint'].get('start_attempted'):
            self.store.reel_checkpoint(job_id,{'start_attempted':True},status='starting',step='starting',message='Đang tạo phiên video cho đúng Page.')
            video_id=await graph.start_reel(token,row['page_id'])
            version_reader=getattr(graph,'upload_version',None)
            version=version_reader(video_id) if callable(version_reader) else None
            patch={'start_ack':True,**({'upload_version':version} if isinstance(version,str) else {})}
            row=self.store.reel_checkpoint(job_id,patch,video_id=video_id)
            self._guard(job_id)
        if not row.get('video_id'):raise AppError('Tiến độ thiếu mã video đã tạo. Không tạo lại phiên.','reel_checkpoint_invalid',409)
        if not row['checkpoint'].get('upload_attempted'):
            self._guard(job_id)
            self.store.reel_checkpoint(job_id,{'upload_attempted':True},status='uploading',step='uploading',message='Đang tải video đã chọn tới Meta.')
            upload_options={'upload_version':row['checkpoint']['upload_version']} if row['checkpoint'].get('upload_version') else {}
            await graph.upload_reel(token,row['video_id'],asset['path'],asset['size'],sha256=asset['sha256'],before_send=lambda:self._guard(job_id),**upload_options)
            row=self.store.reel_checkpoint(job_id,{'upload_ack':True})
            self._guard(job_id)

    async def _finish_video(self,job_id,graph,token):
        row=self._guard(job_id)
        since=(self.clock().astimezone(timezone.utc)-timedelta(hours=24)).isoformat()
        if self.store.reel_publish_count(row['page_id'],since)>=30:
            self.store.reel_update(job_id,status='needs_user',step='rate_limit',message='Page đã có 30 lượt gửi đăng qua ứng dụng trong 24 giờ. Chờ hết giới hạn rồi Tiếp tục.')
            return False
        self.store.reel_checkpoint(job_id,{'finish_attempted':True},status='publishing',step='publishing',message='Đang gửi lệnh xuất bản Reel một lần.')
        await graph.finish_reel(token,row['page_id'],row['video_id'],row['caption'])
        self.store.reel_checkpoint(job_id,{'finish_ack':True})
        self._guard(job_id,verification=True)
        return True

    def _job_telemetry(self, row):
        return ReelTelemetry(self.telemetry_owner, row['request_id'], self.capacity.limit)

    def _graph_for_job(self,row):
        graph = self.graph_factory()
        if self.telemetry_owner and isinstance(graph, ReelGraphClient):
            graph.telemetry = self._job_telemetry(row)
        return graph

    async def _run(self,job_id,*,verify_only=False):
        initial=self.store.reel_job(job_id)
        try:
            split=self.split_waits or initial['step'] in RESUMING
            # Capture mode for the entire attempt, including a live pilot toggle.
            async with nullcontext() if split else self._send_slot(initial):
                row=self.store.reel_job(job_id)
                read_only=verify_only or self._read_only(row)
                row=self._guard(job_id,verification=read_only)
                async with self._graph_for_job(row) as graph:
                    async with self.poll_slots if split else nullcontext():
                        token,_=await self.manager._edit_token(graph,row['page_id'],self._source(row))
                    row=self._guard(job_id,verification=read_only)
                    if read_only:
                        if not verify_only and any(row['checkpoint'].get(phase+'_attempted') and not row['checkpoint'].get(phase+'_ack') for phase in ('start','upload')):
                            self._pause(job_id,'Một bước trước chưa có phản hồi chắc chắn.',uncertain=True)
                        async with self._meta_wait(job_id,split):
                            await self._verify(job_id,graph,token,
                                               manual=verify_only or initial['step']=='resume_manual',
                                               new_manual=verify_only)
                        return
                    if initial['step']!='resume_meta' or not row['checkpoint'].get('upload_ack'):
                        async with self._send_slot(row) if split else nullcontext():
                            await self._send_video(job_id,graph,token)
                    async with self._meta_wait(job_id,split):
                        self._begin_wait(job_id,'processing','processing','Đang chờ Meta xác nhận đã nhận đủ video.')
                        ready=await self._poll(job_id,graph,token,published=False)
                        if ready is None:
                            self._pause(job_id,'Meta chưa xác nhận nhận đủ video. Có thể Tiếp tục để kiểm tra; không tải lại video.')
                            return
                        if ready.get('published'):
                            if split and ready.get('owner_matches') and ready.get('published_url'):
                                self._complete(job_id,ready)
                                return
                            await self._verify(job_id,graph,token)
                            return
                    async with self._send_slot(row) if split else nullcontext():
                        if not await self._finish_video(job_id,graph,token):
                            return
                    async with self._meta_wait(job_id,split):
                        await self._verify(job_id,graph,token)
        except asyncio.CancelledError:
            row=self.store.reel_job(job_id);checkpoint=row['checkpoint']
            uncertain=any(checkpoint.get(phase+'_attempted') and not checkpoint.get(phase+'_ack') for phase in ('start','upload','finish'))
            if self.closing and row['step'] in ('meta_processing','meta_publication','meta_publication_manual') and not checkpoint.get('cancel_requested'):
                # Durable polling boundary. The next scheduler will validate the checkpoint.
                return
            if self.closing and not any(checkpoint.get(name) for name in ATTEMPTS):
                self.store.reel_update(job_id,status='scheduled',step='waiting',message='Ứng dụng đã dừng trước khi gửi video; lịch sẽ tiếp tục khi mở lại.')
            else:
                status='needs_review' if checkpoint.get('finish_attempted') or uncertain or self.closing else 'cancelled'
                self.store.reel_checkpoint(job_id,{'uncertain':True} if uncertain else {},status=status,step='stopped',message='Đã dừng lượt chạy. Tiến độ đã gửi tới Meta được giữ; không tự gửi lại.',finished_at=None)
        except GraphMutationUncertain:self._pause(job_id,'Mất xác nhận từ Meta sau khi gửi yêu cầu. Chỉ kiểm tra trạng thái, không gửi lại.',uncertain=True)
        except (GraphError,AppError) as error:
            row=self.store.reel_job(job_id)
            attempted=any(row['checkpoint'].get(name) for name in ATTEMPTS)
            if isinstance(error,AppError) and error.code.startswith('publication_'):
                self.store.reel_update(job_id,status='needs_review' if attempted else 'scheduled',step='approval',message='Đang giữ lịch; chưa có duyệt hợp lệ cho đúng nội dung và cửa sổ giờ đăng.')
            elif isinstance(error,AppError) and error.code=='page_information_required':
                self.store.reel_update(job_id,status='needs_review' if attempted else 'needs_user',step='page_information',message=error.detail)
            else:self.store.reel_update(job_id,status='needs_review' if attempted else 'needs_user',step='review',message='Chưa hoàn tất Reel. Kiểm tra nguồn token, đúng Page, video và trạng thái Meta; không tự chọn nguồn khác.')
        except Exception:
            row=self.store.reel_job(job_id)
            attempted=any(row['checkpoint'].get(name) for name in ATTEMPTS)
            self.store.reel_checkpoint(job_id,{'uncertain':True} if attempted else {},status='needs_review' if attempted else 'needs_user',step='review',message='Lượt Reel bị gián đoạn. Tiến độ được giữ để kiểm tra; không tự gửi lại yêu cầu đã gửi.')

    def _available(self,row):
        if self.closing or row.get('archived_at') or row['status']=='completed' or row['id'] in self.jobs or row['id'] in self.cancelling:
            raise AppError('Lượt Reel đang chạy, đã hoàn tất hoặc ứng dụng đang dừng.','reel_busy',409)
        if row['page_id'] in self.page_jobs or row['connection_id'] in self.connection_jobs:
            raise AppError('Page hoặc nguồn token đang được lịch khác sử dụng.','reel_busy',409)
        self._source(row)

    async def resume(self,job_id):
        row=self.store.reel_job(job_id);self._available(row)
        self.store.ensure_posting_ready(row['page_id'])
        self._require_approval(row)
        if not self.public(row)['can_resume']:raise AppError('Lượt này chỉ được kiểm tra trạng thái hoặc đã hủy. Không gửi lại bước chưa rõ kết quả.','reel_verify_only',409)
        self.store.reel_update(job_id,status='scheduled',step='waiting',message='Đã tiếp tục lịch; sẽ chỉ thực hiện bước chưa từng gửi khi Page và token sẵn sàng.',finished_at=None)
        return self.public(self.store.reel_job(job_id))

    async def verify(self,job_id):
        row=self.store.reel_job(job_id);self._available(row)
        if not self.public(row)['can_verify']:raise AppError('Lượt này chưa có mã video hoặc chưa cần kiểm tra lại.','reel_not_verifiable',409)
        if not self._has_room():raise AppError('Hai lượt đang chạy; chờ trước khi kiểm tra thêm.','reel_busy',409)
        self._spawn(row,verify_only=True)
        return self.public(self.store.reel_job(job_id))

    async def cancel(self,job_id):
        row=self.store.reel_job(job_id)
        if row['status']=='completed' or row.get('archived_at'):raise AppError('Reel đã hoàn tất; hủy lịch không xóa nội dung trên Meta.','reel_completed',409)
        if job_id in self.cancelling:raise AppError('Lượt Reel đang dừng.','reel_busy',409)
        self.cancelling.add(job_id)
        try:
            self.store.reel_checkpoint(job_id,{'cancel_requested':True})
            task=self.jobs.get(job_id)
            if task:
                task.cancel();await asyncio.gather(task,return_exceptions=True)
            current=self.store.reel_job(job_id)
            if current['status']!='completed':
                uncertain=any(current['checkpoint'].get(phase+'_attempted') and not current['checkpoint'].get(phase+'_ack') for phase in ('start','upload','finish'))
                self.store.reel_checkpoint(job_id,{'uncertain':True} if uncertain else {},status='needs_review' if current['checkpoint'].get('finish_attempted') or uncertain else 'cancelled',step='stopped',message='Đã dừng lịch. Không xóa hoặc gửi lại nội dung đã tới Meta.',finished_at=self._now())
        finally:self.cancelling.discard(job_id)
        return self.public(self.store.reel_job(job_id))

    async def shutdown(self):
        self.closing=True
        tasks=list(self.jobs.values())
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
        self.jobs.clear();self.page_jobs.clear();self.connection_jobs.clear()
