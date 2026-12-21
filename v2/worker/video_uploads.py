"""Bounded admission for short bursts. Never buffer a queued body in the worker."""
import asyncio
from contextlib import asynccontextmanager,contextmanager
import logging

from page_manager.errors import AppError
from page_manager.reel_assets import ReelAssetError


IDLE_SECONDS=20
MAX_PER_OWNER=4
MAX_TOTAL=20
WAIT_SECONDS=1.0
WAIT_PER_OWNER=4
WAIT_TOTAL=20


def busy():
    return AppError('Đang tải video khác. Chờ tải xong rồi thử lại.','video_upload_busy',429)


class UploadTimedOut(ReelAssetError):
    pass


class VideoUploads:
    def __init__(self):
        self.active=0
        self.owners={}
        self.waiters=[]

    def _available(self,owner):
        return self.active<MAX_TOTAL and self.owners.get(owner,(0,0))[0]<MAX_PER_OWNER

    def _wake(self):
        # FIFO among eligible owners: an owner at its limit cannot block others.
        for owner,event in self.waiters:
            if self._available(owner):
                event.set()
                break

    @asynccontextmanager
    async def admit(self,owner,size):
        if self.waiters or not self._available(owner):
            if len(self.waiters)>=WAIT_TOTAL or sum(o==owner for o,_ in self.waiters)>=WAIT_PER_OWNER:
                raise busy()
            event=asyncio.Event()
            ticket=(owner,event)
            self.waiters.append(ticket)
            try:
                self._wake()
                async with asyncio.timeout(WAIT_SECONDS):
                    await event.wait()
            except (TimeoutError,asyncio.CancelledError) as error:
                self.waiters.remove(ticket)
                self._wake()
                if isinstance(error,TimeoutError):raise busy() from None
                raise
            self.waiters.remove(ticket)
        with self.reserve(owner,size):
            self._wake()
            yield

    @contextmanager
    def reserve(self,owner,size):
        # Called only on the worker event loop. No await between checking and
        # reserving capacity. Only admitted streams reserve quota.
        count,reserved=self.owners.get(owner,(0,0))
        if count>=MAX_PER_OWNER or self.active>=MAX_TOTAL:
            raise busy()
        self.owners[owner]=(count+1,reserved+size);self.active+=1
        try:yield
        finally:
            count,reserved=self.owners[owner]
            if count==1:del self.owners[owner]
            else:self.owners[owner]=(count-1,reserved-size)
            self.active-=1
            self._wake()

    def reserved(self,owner):
        return self.owners.get(owner,(0,0))[1]


async def receiving(stream,owner):
    iterator=aiter(stream);received=0
    while True:
        try:
            async with asyncio.timeout(IDLE_SECONDS):chunk=await anext(iterator)
        except StopAsyncIteration:return
        except TimeoutError:
            logging.getLogger(__name__).warning('Video upload idle timeout: workspace=%s received=%d',owner,received)
            raise UploadTimedOut('Luồng tải video đã ngừng gửi dữ liệu quá 20 giây. Kiểm tra mạng rồi tải lại.') from None
        received+=len(chunk)
        yield chunk
