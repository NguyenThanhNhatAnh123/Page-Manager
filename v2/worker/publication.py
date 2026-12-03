"""Direct publication policy for v2, independent of legacy Telegram review."""
from typing import Literal
import os
import json
import logging
from pathlib import Path
from uuid import UUID

from page_manager.reel_inputs import TokenReelInput
from page_manager.reel_scheduler import ReelSlots, TokenReelScheduler


PUBLICATION_POLICY = {
    'mode': 'direct',
    'approval_required': False,
    'telegram_approval': False,
    'repeat_confirmation_required': False,
}


def configured_slots(name, default, maximum):
    raw = os.environ.get(name, str(default))
    digits = raw.lstrip('0')
    if digits.isascii() and digits.isdecimal() and len(digits) <= len(str(maximum)):
        value = int(digits)
        if 1 <= value <= maximum:
            return ReelSlots(value)
    raise ValueError(f'{name} must be an integer from 1 to {maximum}')


def dev_read_only():
    return os.environ.get('PM_DEV_READ_ONLY') == '1'


def queue_pilot_owners():
    marker=os.environ.get('PM_VIDEO_MAINTENANCE_FILE')
    if not marker:
        return set()
    path=Path(marker).with_name('queue-pilot.json')
    try:
        owners=json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(owners,list):
            raise ValueError('Expected an owner list')
        return {str(UUID(owner)) for owner in owners}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError, AttributeError):
        logging.getLogger(__name__).warning('Invalid queue pilot configuration')
        return set()


def publication_policy():
    return dict(PUBLICATION_POLICY) | ({'mode':'dev_read_only','posting_enabled':False} if dev_read_only() else {})


def ensure_meta_writes_allowed():
    if dev_read_only():
        from page_manager.errors import AppError
        raise AppError('Bản dev/test đang khóa đăng Reel và sửa nội dung trên Meta. Lịch sử đã đăng được giữ nguyên.','dev_read_only',409)

AGENT_INSTRUCTIONS = (
    'Mỗi MCP token chỉ truy cập kho của chủ token; không trả token Meta. '
    'Seller đã chọn đăng trực tiếp, không duyệt Telegram. '
    'Khi seller giao video để đăng và đã rõ Page cùng nguồn System User, '
    'gọi pages_reel_now ngay nếu không có giờ hẹn; nếu có giờ hẹn, dùng pages_reel_schedule. '
    'Dùng caption đã giao hoặc đã thống nhất; nếu không có thì được để trống. '
    'không hỏi xác nhận lại và không tạo yêu cầu duyệt. '
    'Chỉ hỏi thông tin còn thiếu, không tự đoán Page hoặc nguồn token. '
    'Giữ nguyên request_id UUID khi thử lại. Nếu chưa rõ Meta đã đăng hay chưa, '
    'dùng pages_reel_get/pages_reel_verify, không tạo lệnh đăng khác.'
    ' Chỉ báo đăng thành công khi job hoàn tất và có published_url.'
    ' Khi sửa thông tin Page, đọc pages_edit_options với đúng page_id và connection_id trước; '
    'chỉ gửi các trường seller đã yêu cầu qua pages_edit và giữ nguyên request_id UUID. '
    'Nếu đổi danh mục theo tên, tra ID bằng pages_categories; không tự đoán ID hoặc tên tương đương. '
    'outcome=accepted chỉ xác nhận Meta tiếp nhận; đọc lại bằng pages_edit_options để kiểm tra giá trị. '
    'Nếu outcome=failed/unknown/partial, báo đúng kết quả và không tự tạo request_id mới để gửi lại.'
    ' Đổi avatar/ảnh bìa: tải JPEG/PNG từ máy khách bằng pages_images_upload (base64 do client mã hóa, không in trong chat), '
    'hoặc dùng pages_images_upload_info để tải byte ảnh qua HTTP bằng cùng MCP token; '
    'sau đó gọi pages_edit_image với image_id, kind avatar/cover, Page, nguồn và UUID cố định. '
    'Không dùng đường dẫn file trên server hoặc tự tải URL ảnh bên ngoài. Không cần mở Facebook trong trình duyệt cho luồng API này. '
    'Nếu mất phản hồi, đọc pages_edit_image_status; giữ UUID và không tự tải ảnh/gửi Meta lần nữa khi kết quả chưa rõ. '
    'Sau accepted, đối chiếu cover_photo_id từ pages_images_current với uploaded_photo_id của receipt; '
    'với avatar, dùng pages_images_current(include_avatar=true) để xem ảnh hiện tại. '
    'Quyền ghi MCP không tự cấp thêm quyền Meta: nếu Meta từ chối, báo đúng lỗi quyền của nguồn đã chọn.'
)


class DirectReelInput(TokenReelInput):
    """Keep core validation/idempotency while excluding review-only modes."""
    publish_mode: Literal['scheduled'] = 'scheduled'
    approve_by: None = None
    review_batch: None = None
    approval_policy: None = None


class DirectReelScheduler(TokenReelScheduler):
    """Reuse source, asset, checkpoint and duplicate-send guards, without review.

    Legacy review tables may remain as history in an upgraded v2 namespace.
    Neither their settings nor queued review tickets control v2 publication.
    """
    def _recover(self):
        # Only reattach waits explicitly parked by this scheduler. Other interrupted
        # writes retain the conservative recovery rules, including a lost start ACK.
        with self.store.connect() as db:
            parked=db.execute("""SELECT * FROM reel_jobs WHERE archived_at IS NULL AND
                ((status='processing' AND step='meta_processing') OR
                 (status='verifying' AND step IN ('meta_publication','meta_publication_manual')) OR
                 (status='starting' AND step IN ('resume_meta','resume_manual')))""").fetchall()
            for record in parked:
                row=self.store._reel_row(record)
                cp=row['checkpoint']
                if not row.get('video_id') or cp.get('cancel_requested'):
                    continue
                # A manual verification can originate from a row with no finish
                # intent. Never turn that verification into permission to publish.
                if row['step'] in ('meta_publication_manual','resume_manual'):
                    db.execute("UPDATE reel_jobs SET status='scheduled',step='resume_manual' WHERE id=?",(row['id'],))
                    continue
                read_only=row['step'] in ('meta_publication','resume_meta') and self._read_only(row)
                clean_upload=(row['step'] in ('meta_processing','resume_meta') and cp.get('start_ack')
                              and cp.get('upload_ack') and not self._read_only(row))
                if clean_upload or read_only:
                    db.execute("UPDATE reel_jobs SET status='scheduled',step='resume_meta' WHERE id=?",(row['id'],))
        super()._recover()

    def _due(self):
        if not self.split_waits:
            return super()._due()
        # Keep a single busy token from hiding eligible work beyond the first page.
        clauses=["status='scheduled'", "archived_at IS NULL", "julianday(scheduled_at)<=julianday(?)"]
        args=[self._now()]
        for column,reserved,locks in (('page_id',self.page_jobs,self.manager.page_locks),
                                      ('connection_id',self.connection_jobs,self.manager.locks)):
            keys=set(reserved).union(key for key,lock in locks.items() if lock.locked())
            if keys:
                clauses.append(column+' NOT IN ('+','.join('?' for _ in keys)+')')
                args.extend(keys)
        with self.store.connect() as db:
            query=('SELECT * FROM (SELECT reel_jobs.*, row_number() OVER '
                   '(PARTITION BY connection_id ORDER BY scheduled_at,id) AS source_rank FROM reel_jobs WHERE '
                   +' AND '.join(clauses)+') AS due WHERE source_rank=1 ORDER BY scheduled_at,id LIMIT 32')
            return [self.store._reel_row(row) for row in db.execute(query,args)]

    def status(self):
        values=super().status() | {'publication_policy': publication_policy(), 'split_meta_wait': self.split_waits, 'waiting_meta_count': len(self.waiting_meta)}
        values.update(publish_slots=self.capacity.limit, publish_slots_in_use=self.capacity.in_use,
                      reel_poll_slots=self.poll_slots.limit, reel_poll_slots_in_use=self.poll_slots.in_use)
        if dev_read_only():values.update(scheduler_running=False,scheduler_healthy=True,active_count=0,publication_disabled=True)
        return values

    def tick(self):
        if dev_read_only():return
        return super().tick()

    def public(self, row):
        values = super().public(row)
        for name in ('approval_policy', 'review_batch', 'approve_by'):
            values.pop(name, None)
        values['publication_policy'] = publication_policy()
        if dev_read_only():values.update(can_cancel=False,can_resume=False,can_verify=False)
        if values['status'] == 'scheduled' and values['step'] == 'approval':
            values.update(step='waiting', message='Đã xếp lịch đăng trực tiếp; sẽ chạy khi đến giờ.')
        return values

    def _approval(self, row, *, create=False):
        return {
            'required': False, 'can_publish': True, 'state': 'not_required',
            'reason': None, 'request_id': None, 'binding_hash': None,
            'approve_by': None, 'publish_window_end': None,
        }

    def _backfill_approvals(self):
        # Do not create legacy review tickets when scanning scheduled jobs.
        return None
