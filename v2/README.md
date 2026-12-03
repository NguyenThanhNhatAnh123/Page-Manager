# PageManager v2

Seller là tên hiển thị mới của vai trò `owner`. Page có nhãn/bộ lọc Đã đổi thông tin hoặc Chưa đổi thông tin; Page mới đồng bộ mặc định chưa đổi, bổ sung token không xóa trạng thái Page đã có. Lịch đăng hỗ trợ chọn ngày và xem Ngày cùng phân trang. Thống kê và nội dung gần đây có Mở bài viết, ưu tiên permalink Meta và đường dẫn Facebook an toàn theo ID khi cần.

Đã kiểm tra MCP trên 20 tài khoản thật của môi trường local bằng giao thức và cả Codex/Claude CLI: mỗi CLI 20/20. Người dùng yêu cầu đổi toàn bộ mật khẩu; bước đổi lần đầu đã hoàn tất và tạo lại personal MCP token theo từng kho. Báo cáo không chứa bí mật ở [kiểm tra 20 tài khoản và restore](qa/seller-mcp-20-and-transfer.json). Gói dữ liệu thật chỉ được xuất mã hóa ra ngoài Git; xem [bàn giao server](../SERVER-HANDOFF.md).

Rust gateway + Python Meta worker + React/TypeScript frontend. Mỗi tài khoản có một namespace PostgreSQL, khóa mã hóa token dẫn xuất riêng và thư mục video riêng. Tối đa **20 tài khoản tổng cộng**, mặc định gồm `admin` và `user02` đến `user20`. Admin cũng có kho nghiệp vụ riêng.

Server Windows 11 có thể chạy trực tiếp, không cần Ubuntu/Hyper-V/WSL/Docker: xem [bộ native Windows](server/windows/README.md). Domain dự kiến **eagleglobal2027.com**. Máy hiện tại chỉ dev/test, không đăng ký service server hoặc đổi DNS. CI Windows build Rust/MSVC và kiểm tra worker, 20 kho, gateway, task SYSTEM và bundle; việc chạy trên máy bật Smart App Control vẫn phụ thuộc độ tin cậy/chữ ký của executable và thư viện Python.

Trên máy dev dùng **`START-V2-DEV.bat`**, dừng bằng **`STOP-V2-DEV.bat`**. Đây là database dev riêng, không đọc `.env`/kho Page cũ. Xem [hướng dẫn dev/test và probe MCP CLI](examples/windows-dev.md).

Quản trị viên có thể tạo, sửa tên hiển thị/tên đăng nhập, đổi quyền, khóa, reset mật khẩu và xóa tài khoản trong **Người dùng**, tối đa 20 tài khoản. Xóa tài khoản thu hồi quyền đăng nhập/MCP và giữ kho theo UUID trong bản lưu trữ; tài khoản mới luôn có UUID/kho mới. Không xóa chính mình hoặc quản trị viên hoạt động cuối cùng; tài khoản còn lịch chưa kết thúc cần xử lý trước. Token System User có tạo/sửa/thay/xóa credential riêng từng kho; xóa token ngắt kết nối, giữ lịch sử Page/Reel. MCP token cá nhân có đổi tên, đổi quyền và thu hồi.

Kho admin đã được sao chép theo yêu cầu từ Codespaces sang dev local: 43 Page, hai token, 32 video và 32 Reel hoàn tất. **`PM_DEV_READ_ONLY=1`** khóa scheduler cùng HTTP/MCP đăng, đặt lịch và sửa nội dung Meta; thao tác quản trị local và đồng bộ thống kê vẫn dùng được. ID/trạng thái lịch sử cũ được bảo toàn. Không bật đăng thật trong bản dev này.

## Phạm vi

- Giữ lõi Python `PageManager`, `TokenReelAssets`, `TokenReelScheduler`, revision token, UUID chống trùng và checkpoint trước mỗi lệnh Meta.
- FE mới: sáng/tối, Tổng quan, Pages, Thư viện, Lịch tháng/tuần/danh sách, soạn và xem lại Reel, đăng ngay, đặt lịch, sửa lịch chưa chạy, hủy/tiếp tục/xác minh, thống kê, hoạt động, tài khoản và MCP.
- Token System User được mã hóa bằng Fernet với khóa riêng dẫn xuất từ khóa máy chủ + UUID seller. Không trả lại token Meta cho trình duyệt hoặc MCP.
- Đăng nhập thành công ghi yêu cầu đồng bộ bền vững vào `pm_sync_requests`. Worker chỉ đồng bộ kho của người đó; hợp nhất yêu cầu đang chờ/chạy và giới hạn yêu cầu đăng nhập/thủ công trong 60 giây sau lần hoàn tất. Đăng xuất không hủy lịch đã lưu.
- Đồng bộ nền **12 giờ/lần**, độc lập với phiên web 30 ngày và không cần đăng nhập lại. Chỉ quét kho đang hoạt động có token kết nối; tối đa hai kho đồng bộ cùng lúc. `PM_ANALYTICS_SYNC_HOURS=24` đổi sang 24 giờ. Hàng đợi và lần chạy tiếp theo nằm trong PostgreSQL; worker phục hồi lượt chưa xong sau khi khởi động lại. Máy và ứng dụng phải đang chạy.
- Nút **Đồng bộ ngay** ở Tổng quan, Page và Thống kê dùng cùng hàng đợi. Mỗi lượt cập nhật danh sách Page, thông tin Page (gồm follower), phát hiện video và lấy view/comment/share. Meta không trả chỉ số nào thì giữ số không-null gần nhất; không suy diễn số thiếu thành 0. Phiên web dài hơn không gia hạn token Meta; token lỗi cần được cập nhật riêng.
- Phiên web có hạn cố định **30 ngày** từ lúc đăng nhập hoặc đổi mật khẩu, kể cả khi không hoạt động. Cookie và hạn trong PostgreSQL dùng cùng thời lượng; thao tác đọc không gia hạn. Đăng xuất, đổi/reset mật khẩu hoặc khóa tài khoản vẫn vô hiệu hóa phiên. Phiên cũ cần đăng nhập lại để nhận thời hạn mới. Thời hạn này độc lập với thời gian tự dừng của Codespaces.
- Lượt phát dùng `fb_reels_total_plays` (gồm phát lại). Bình luận/chia sẻ chỉ được tách khi Meta trả object có khóa tương ứng; không tách một tổng chung. Giá trị không đọc được được lưu là NULL, giữ số đọc được trước đó cùng thời điểm lấy.
- Nội dung đã đăng qua công cụ được theo dõi theo đúng `video_id`. API danh sách video của Page được đọc theo nhóm 50, giữ cursor để tiếp tục các lượt sau. Video không có bộ chỉ số Reel vẫn có thể xuất hiện với chỉ số thiếu; UI nêu rõ độ đầy đủ.
- Một worker duy nhất giữ PostgreSQL advisory lock, kiểm tra lease mỗi vòng. Mất lease dừng scheduler và giữ checkpoint. Tối đa 4 tác vụ đăng toàn hệ thống, 2 lịch đang xử lý trong mỗi kho.
- Pipeline idea/producer/Podsach/audio/Chrome không được khởi động trong v2.
- V2 đăng trực tiếp, không tạo hoặc chờ duyệt Telegram. Khi seller giao video để đăng và đã rõ Page/nguồn, agent gọi lệnh luôn, không hỏi xác nhận lại: không có giờ hẹn thì đăng ngay, có giờ hẹn thì đặt lịch; caption dùng nội dung đã giao/đã thống nhất hoặc để trống. API/MCP không kế thừa mặc định duyệt của lõi cũ. Scheduler v2 giữ nguyên kiểm tra Page/token/file, checkpoint và cơ chế chống đăng trùng.

## Tách kho nhiều người dùng

Gateway lấy UUID seller từ session hoặc personal MCP token đã xác thực, rồi tự tạo header nội bộ gửi sang worker. Header/query/đối số do máy khách gửi không chọn được kho khác. Vai trò `admin` quản lý tài khoản; các API nghiệp vụ và MCP của admin vẫn dùng kho riêng của chính admin.

Mỗi UUID có schema `w_<UUID>`, thư mục video, khóa mã hóa token dẫn xuất, avatar cache và bộ lập lịch riêng. Page ID, connection ID, job ID hoặc request UUID giống nhau ở hai kho vẫn được giải quyết độc lập. Chống trùng video theo hash chỉ tìm trong kho đang xác thực. Số liệu, lịch sử đo, nhật ký và yêu cầu đồng bộ đăng nhập đều gắn với seller.

FE xóa cache và đóng nội dung đang soạn khi phiên thay đổi ở tab khác. Phản hồi API/upload thuộc phiên cũ bị bỏ qua, kể cả lỗi 401 đến muộn. Một profile trình duyệt dùng chung cookie giữa các tab; dùng profile riêng nếu cần đồng thời nhiều tài khoản. Thông báo giữa tab chỉ lưu nonce ngẫu nhiên, không lưu token hoặc dữ liệu kho.

Phạm vi cách ly này nằm ở ứng dụng, schema và đường dẫn lưu trữ. Tài khoản vận hành có quyền vào hệ điều hành hoặc PostgreSQL vẫn quản trị được dữ liệu; quyền reset mật khẩu của admin được giữ. Kiểm tra dùng database và người dùng thử riêng, không khóa hoặc sửa dữ liệu tài khoản thật. Xem [báo cáo tách kho](qa/multi-user-isolation.json).

## Cấu trúc

```text
gateway/              Rust API, session/CSRF, quản trị, personal MCP token, proxy
worker/               Adapter Meta, scheduler, thống kê, MCP JSON-RPC
frontend/             React, TypeScript, TanStack Query, Lucide, Inter cục bộ
migrations/001.sql    Tài khoản, phiên đăng nhập, MCP token, hàng đợi sync
scripts/              Provisioning, launcher, container supervisor
tests/                Kiểm thử PostgreSQL và harness FE chỉ đọc
../meta-page-manager/backend/page_manager/postgres.py
                      Persistence adapter cho lõi Python cũ
```

## Chạy Windows

**Server riêng cần chạy 24/24:** dùng [bộ cài và hướng dẫn Windows 11 server](server/README.md). Phương án Hyper-V + Ubuntu Server 24.04 LTS + Docker Engine có tự khởi động khi chưa đăng nhập Windows, restart policy cho cả PostgreSQL/app, health timer, log rotation và backup. Bộ cài tách khỏi máy dev/Codespaces; phần dưới là launcher Windows phục vụ phát triển/thao tác trực tiếp, không phải Windows Service vận hành 24/24.

Cần Python 3.12+, Node.js 22+, Rust 1.90+ và linker MSVC/Windows SDK, PostgreSQL 17/18. PostgreSQL cần cho phép tạo schema trong database ứng dụng. Không dùng chung database với ứng dụng khác.

1. Sao chép `.env.example` thành `.env`, cấu hình `DATABASE_URL` và hai khóa độc lập. Có thể tạo khóa bằng Python `secrets.token_hex(32)` và `cryptography.fernet.Fernet.generate_key()`; không đưa khóa vào source hoặc chat.
2. Tạo database/user PostgreSQL riêng rồi chạy `powershell -File .\setup.ps1`. Launcher portable PostgreSQL là tùy chọn `-Portable` khi đã có binary chính thức dưới `.tools/postgres/pgsql` và hệ điều hành cho phép khởi tạo thư mục dữ liệu.
3. Chạy `powershell -File .\start.ps1 -Build`, hoặc dùng `../START-V2.bat` sau khi build.
4. Mở `http://127.0.0.1:8020`. Thông tin ban đầu được ghi vào `.runtime/initial-users.txt` với ACL riêng. Đổi mật khẩu lần đầu; sau khi giao thông tin cho đúng seller, xóa bản mật khẩu ban đầu.

`start.ps1` không dừng dịch vụ PageManager cũ. Không chạy hai scheduler trên cùng dữ liệu. Bản cũ tiếp tục dùng SQLite; chỉ khi truyền `database_url` và namespace thì lõi mới sử dụng PostgreSQL.

## Docker/Linux

Tại thư mục `v2`, cấu hình `.env` với `POSTGRES_PASSWORD` (nên dùng chuỗi hex), `PM_INTERNAL_KEY`, `PM_ENCRYPTION_KEY`, `PM_PUBLIC_ORIGIN`. Sau đó:

```sh
docker compose up --build -d
docker compose logs app
```

Chỉ cổng giao diện 8020 và PostgreSQL 55432 được bind vào loopback; worker 8021 nằm nội bộ. Mật khẩu ban đầu nằm trong volume `/data/initial-users.txt`, đọc bằng `docker compose exec app cat /data/initial-users.txt` trên máy chủ, không gửi vào log/chats. Lần khởi động sau giữ nguyên tài khoản.

Để 20 người truy cập từ máy khác, đặt reverse proxy HTTPS trước gateway, cấu hình đúng `PM_PUBLIC_ORIGIN`, bật `PM_COOKIE_SECURE=true`, và quản lý quyền truy cập mạng tại máy chủ. Không đưa worker hoặc PostgreSQL ra Internet. Vite dev proxy cần `PM_PUBLIC_ORIGIN` khớp origin FE đang dùng; bản build được gateway phục vụ trực tiếp.

## MCP Codex / Claude

Mở **Cài đặt → Codex & Claude**, tạo token cá nhân, dùng URL `/mcp` và header `Authorization: Bearer <personal-token>`. Token mới mặc định **toàn quyền nghiệp vụ trong kho của chủ token**: quản lý nguồn System User/Page, đọc thống kê, tải video, đăng ngay, tạo/sửa/hủy/tiếp tục/xác minh lịch Reel. Vẫn có lựa chọn chỉ đọc. Token cũ chỉ đọc có nút **Cấp toàn quyền**; không tự đổi các token cũ. Sau khi đổi quyền, kết nối lại MCP để máy khách tải lại danh sách công cụ. Mỗi token có hạn 1–90 ngày, có thể thu hồi; không cấp quyền kho khác, tài khoản hoặc quản trị hệ thống. Token Meta đã mã hóa không được đọc ngược qua MCP.

Để dùng từ máy khác, triển khai gateway sau HTTPS reverse proxy, đặt `PM_PUBLIC_ORIGIN=https://<ten-mien-may-chu>` và `PM_COOKIE_SECURE=true`. Worker/PostgreSQL giữ nội bộ. Trong **Kết nối từ máy khác**, chọn Codex hoặc Claude để sao chép cấu hình đúng URL của máy chủ. Đặt MCP token cá nhân vào biến môi trường `PAGEMANAGER_MCP_TOKEN` trên máy kết nối và khởi động lại ứng dụng. Các mẫu ở `examples/` chỉ chứa biến môi trường, không chứa token thật. Mẫu Codex tự duyệt công cụ riêng server `pagemanager`; mẫu Claude có rule `mcp__pagemanager__*` riêng, không thay đổi quyền công cụ khác. Cú pháp đối chiếu [Codex MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) và [Claude MCP](https://code.claude.com/docs/en/mcp).

Giữ các tên core của connector hiện có: `via_status`, `pages_overview`, `pages_connections`, `pages_list`, `pages_events`, `pages_reels_config`, `pages_reels_assets`, `pages_reels_list`, `pages_reel_get`, `via_operation_status`. Các tham số timezone/filter/phân trang của các tool đọc core được giữ. Bổ sung `pages_analytics`, `pages_analytics_sync`, `pages_reel_schedule`, `pages_reel_cancel`, `pages_reel_verify`.

Tool tạo lịch dùng `request_id` UUID cố định: gửi lại đúng nội dung lấy lịch cũ, đổi nội dung với cùng UUID trả conflict. `via_operation_status` tra UUID trong sổ lịch mới; không nhập nhật ký MCP bên ngoài gói source này. Các tool idea/video-source/Chrome nằm ngoài phạm vi lõi được giữ và không được giả lập trong v2.

Khi kết nối, MCP trả chính sách `publication_policy.mode=direct`, không duyệt Telegram và không yêu cầu xác nhận lại cho video đã được seller giao đăng. Agent dùng `pages_reel_now` để đăng ngay, `pages_reel_schedule`/`pages_reel_create` để đặt lịch. Chỉ hỏi dữ liệu còn thiếu; không đoán Page khi chưa rõ. Hướng dẫn đưa vào dự án Codex/Claude ở `examples/agent-publication-instructions.md`. Sau cập nhật, kết nối lại MCP để nhận chính sách và schema mới.

MCP đầy đủ có thêm `pages_get`, `pages_edit_options`, `pages_categories`, `pages_connection_create`, `pages_connection_update`, `pages_connection_check`, `pages_connection_sync`, `pages_connection_disconnect`, `pages_manage`, `pages_refresh`, `pages_edit`, `pages_reel_create` (alias tạo lịch), `pages_reel_now`, `pages_reel_amend`, `pages_reel_resume`, `pages_reels_upload_info`. Upload video từ máy khách dùng HTTP `POST /api/reels/assets` với cùng Bearer token, `Content-Type: application/octet-stream` và `X-Filename`; không nhận đường dẫn file tùy ý của máy chủ.

Đổi danh mục theo tên: dùng `pages_categories` với `page_id`, `connection_id`, `search` để lấy ID Meta, rồi gửi ID trong `category_ids` của `pages_edit` cùng UUID cố định. Kết quả `complete=false` chỉ ra taxonomy chưa đầy đủ; không đoán ID khi không tìm thấy tên chính xác. `pages_edit` báo `isError=true` nếu Meta từ chối hoặc kết quả chưa rõ; không tạo UUID khác để gửi lại. `accepted` là xác nhận tiếp nhận, cần đọc lại bằng `pages_edit_options` và dùng `pages_refresh` khi muốn cập nhật dữ liệu giao diện.

### Avatar và ảnh bìa qua MCP

1. Đọc `pages_edit_options` với đúng `page_id` và `connection_id`. Chỉ dùng ảnh người dùng giao cho Page đó.
2. Gọi `pages_images_upload` với `mime` (`image/jpeg` hoặc `image/png`) và `image_base64` do máy khách mã hóa từ tệp. Không in base64 trong chat. Có thể dùng `pages_images_upload_info` để lấy hướng dẫn tải byte ảnh bằng HTTP `POST /api/page-images`, cùng Bearer MCP token; cách này phù hợp với tệp lớn. Hai cách đều chỉ lưu ảnh tạm, chưa thay đổi Facebook.
3. Lấy `image.id` rồi gọi `pages_edit_image` với `page_id`, `connection_id`, `kind` (`avatar` hoặc `cover`), `image_id` và `request_id` UUID cố định. Không nhận URL ảnh ngoài hoặc đường dẫn file trên máy chủ.
4. Nếu mất phản hồi, dùng `pages_edit_image_status` với cùng Page/nguồn/UUID. Không tạo UUID mới để tự tải ảnh hoặc gửi Meta lại. Receipt vẫn đọc/gửi lại an toàn sau khi ảnh tạm hết hạn; cùng UUID với ảnh/Page/nguồn/loại khác bị từ chối.
5. Sau `accepted`, đối chiếu `cover_photo_id` từ `pages_images_current` với `uploaded_photo_id` của receipt. Với avatar, `pages_images_current(include_avatar=true)` đọc ảnh mới từ Meta và trả PNG an toàn dưới dạng MCP image content để xem trực tiếp. Cache avatar của các kho đang mở được làm mới sau lượt áp dụng ảnh.

Kho ảnh riêng theo UUID nhận JPEG/PNG một khung, tối đa 8 MiB và 20 triệu điểm ảnh mỗi tệp. Mỗi tài khoản có 10 GiB và 8.000 ảnh. Ảnh hết hạn sau 30 ngày kể từ lần tải gần nhất. Gọi MCP `pages_images_set_pin` với `image_id` và `pinned: true` để giữ lâu dài. Ảnh ghim vẫn tính vào cả hai hạn mức. Bỏ ghim bắt đầu kỳ hạn 30 ngày mới. `pages_images_list` trả `pinned` và `expires_at` (null khi ghim). Worker quét dọn mỗi giờ. ID ràng buộc MIME và bytes, giữ nguyên khi ghim hoặc chuyển đĩa.

Trên Windows dùng `Deploy-Release.ps1 -ImageDestination D:\PageManager\images` cùng bundle và checksum đã xác minh. Bộ chuyển chờ các lượt đang chạy, dừng runtime, kiểm chứng ID và thời điểm của mọi ảnh trước khi thêm `PM_IMAGE_DIR` vào cấu hình. Bản gốc được dọn sau khi bản mới qua health và đối soát. Danh sách di chuyển nằm trong `image-manifest.json` ở thư mục audit riêng của server.

MCP token có quyền ghi mới được tải/áp dụng ảnh. Payload MCP lớn chỉ dành cho `pages_images_upload`, tối đa 12 MiB để chứa ảnh base64; các công cụ JSON khác vẫn giới hạn 64 KiB. Upload HTTP truyền byte ảnh theo luồng và vẫn kiểm tra giới hạn 8 MiB tại worker. `PM_DEV_READ_ONLY=1` cho phép chuẩn bị ảnh trong kho nhưng chặn áp dụng ảnh lên Meta.

Luồng API này không cần mở Facebook trong trình duyệt. Quyền MCP không tự cấp quyền Meta; nguồn Page vẫn phải đáp ứng yêu cầu của [Page Picture](https://developers.facebook.com/docs/graph-api/reference/page/picture/), [Page Photos](https://developers.facebook.com/docs/graph-api/reference/page/photos/) và [Page cover](https://developers.facebook.com/docs/graph-api/reference/page/). Nếu Meta từ chối sau khi đã tải photo, kết quả là `partial` với thông báo quyền phù hợp, không báo thành công hoặc tự tải lại. Kết nối lại MCP sau cập nhật để nhận công cụ mới.

## Danh sách Page

Pages hiển thị lưới 3/2/1 cột theo độ rộng, giữ tìm tên/ID, lọc đang quản lý/đã gỡ và phân trang từ máy chủ (12/24/48 Page mỗi trang). Thẻ gồm avatar, tên/UID, trạng thái, nguồn System User và bốn chỉ số. Người theo dõi dùng `details.followers_count`, kèm thời điểm đọc thực tế trong tooltip; lượt phát/bình luận/chia sẻ là tổng tích lũy của các Reel được theo dõi, lấy số không-null gần nhất cho từng chỉ số. Tooltip nêu số Reel có dữ liệu. Chưa có số liệu hiển thị `—`, số 0 thật hiển thị `0`; không gán nhãn 30 ngày hoặc tăng trưởng 7 ngày khi chưa có dữ liệu tương ứng. Chỉ tổng hợp cho các Page trong cửa sổ phân trang đang trả về, không thêm cuộc gọi Meta khi mở danh sách.

Chọn **Lọc theo System User** để xem từng nhóm, hoặc bấm tên nguồn ở chân thẻ Page. Mỗi nguồn hiển thị số Page đang quản lý; đổi nguồn quay về trang đầu, giữ từ khóa và kích thước trang. Nút **Bỏ lọc nguồn** về danh sách tổng. Page có nhiều nguồn xuất hiện trong từng nhóm và chỉ một lần trong danh sách tổng. API/MCP v2 lọc theo liên kết nguồn hiện hành; liên kết cũ, token đã thay hoặc nguồn đã ngắt không còn thuộc nhóm hiện tại. Luồng legacy giữ cách lọc lịch sử cũ. Danh sách nguồn và Page đều được phân trang ở máy chủ, trong đúng kho người dùng. Xem [báo cáo phân loại System User](qa/system-user-groups.json).

## Kiểm thử

### Danh sách và lịch theo System User

Lịch đăng mặc định hiển thị các nguồn System User, dùng tên Meta khi có và nhãn nguồn làm thông tin phụ. Chọn nguồn để mở lịch riêng, phân trang 12 mục. Bộ lọc tháng/trạng thái áp dụng ở máy chủ; tuần dùng khoảng ngày theo múi giờ từng lịch, gồm cả ngày thuộc tháng liền kề. Ô ngày chỉ mở tối đa ba lịch trên trang đang xem, có lối mở danh sách ngày khi cần.

`GET /api/reels/groups` phân trang các nguồn và tổng hợp trạng thái trong tháng. `GET /api/pages?sort=views_desc|followers_desc|name` xếp toàn bộ tập kết quả trước khi phân trang; giá trị thiếu xuống cuối, các trường phụ và ID giữ thứ tự ổn định. Kho và phạm vi kết nối vẫn lấy từ người dùng đã xác thực.

`GET /api/analytics?sort=views_desc|recent&band=all|under_10k|10k|50k|100k|unknown` áp dụng thứ tự và nhóm trước khi phân trang. Nhóm 10k là `[10.000,50.000)`, 50k là `[50.000,100.000)`, 100k là từ 100.000; NULL có nhóm riêng. Các nhóm không chồng lặp, dùng giá trị đọc được gần nhất. Lượt xem trong giao diện vẫn là lượt phát gồm phát lại theo Meta, không phải người xem duy nhất.

Ảnh QA trong `qa/calendar-*.jpg`, `qa/analytics-*.jpg` và `qa/pages-sort-mobile.jpg` dùng dữ liệu giả trong database thử riêng, không phải tên Page/token/số liệu thật. Xem `qa/catalog-calendar-refresh.json` để biết phạm vi kiểm tra.

Bản cập nhật này đã qua [CI Linux với PostgreSQL 18](https://github.com/NguyenThanhNhatAnh123/Page-Manager/actions/runs/44056568228) và được triển khai trên Codespaces. Kiểm tra chỉ đọc xác nhận phân nhóm lịch, hai cách sắp xếp Page, nhóm lượt xem và bundle FE mới; 32 lịch đã hoàn tất trước cập nhật vẫn giữ nguyên Page, request UUID, video ID và trạng thái.

```powershell
$env:PM_TEST_DATABASE_URL = 'postgresql://testuser:testpassword@127.0.0.1:5432/pagemanager_test'
.\.venv\Scripts\python.exe -m pytest tests -q
cargo build --locked --manifest-path gateway/Cargo.toml
cd frontend
npm ci
npm run build
```

Database kiểm thử phải riêng và dùng một lần. Bộ test tạo 20 seller thử nghiệm, reset các schema `w_<UUID>` của chính các tài khoản thử đó. Không dùng database thật. `tests/preview_server.py` là harness FE chỉ đọc: bắt buộc `PM_TEST_DATABASE_URL`, tắt Meta và scheduler, không được dùng làm máy chủ ứng dụng.

Trên máy thực hiện thay đổi ngày 16/11/2026: FE build và 220 kiểm thử lõi cũ đạt; 23 kiểm thử worker/PostgreSQL đạt qua PGlite phát triển. Ba kiểm thử gateway đang được bỏ qua trên máy này, có workflow CI để chạy với Rust và PostgreSQL thật. Build/chạy Rust chưa được xác minh do Smart App Control chặn công cụ/build script Rust (`os error 4551`); khởi tạo PostgreSQL native gặp giới hạn quyền thư mục. Theo lựa chọn của người dùng, giữ nguyên bảo vệ Windows, không cài WSL hoặc Build Tools. PGlite không thay thế PostgreSQL production và không chứng minh tính đồng thời/lease nhiều process.

Lượt kiểm tra Meta ban đầu trên Windows chỉ đọc đã xác thực System User và thấy đủ 11 Page; đọc 3 Page và view/bình luận của 3 video thành công. Số chia sẻ trong mẫu chưa được Meta trả riêng nên giữ null. Lượt này sửa bộ lọc Graph để cho phép đúng ba edge thống kê cần dùng; 194 kiểm thử liên quan đạt. Xem `qa/verification.json`. Kết quả triển khai thật và nhập token vào tenant được cập nhật bên dưới.

`scripts/check_live_meta.py` là công cụ đọc thử riêng: nhập token qua prompt ẩn; `--cache` lưu mã hóa trong runtime riêng, `--use-cache --metrics` đọc lại và thử mẫu chỉ số. Báo cáo không chứa tên/ID/token; không ghi vào database người dùng hoặc chạy scheduler. Cache thử không thay thế thao tác thêm nguồn System User vào đúng kho sau khi v2 chạy.

[CI Linux mới nhất đã đạt](https://github.com/NguyenThanhNhatAnh123/Page-Manager/actions/runs/44042796773): build Rust 1.90/FE; 27 kiểm tra worker với PostgreSQL 18; 6 kiểm tra gateway thật và 6 kiểm tra FE. Gồm 20 đăng nhập đồng thời, CSRF, phân quyền kho/MCP, giả mạo seller, chặn video chéo kho, thu hồi phiên/token riêng từng chủ và session 30 ngày. Bài kiểm tra session làm cũ `last_seen` 29 ngày, đăng nhập tài khoản khác để chạy cleanup, xác nhận phiên còn hợp lệ và hạn không trượt; sau đó đặt hạn đã qua và xác nhận 401. Bộ Docker triển khai cũng build và khởi chạy thành công với PostgreSQL 18 mới, health check đạt và đủ 20 tài khoản. Bảo vệ mật khẩu và giới hạn 4 phép xác thực đồng thời vẫn giữ.

Lượt chạy thật sau đó: Codespaces đã dựng thành công cả image môi trường và stack ứng dụng; bản sửa kho Yarn được [CI kiểm tra lại](https://github.com/NguyenThanhNhatAnh123/Page-Manager/actions/runs/44018046462). Health qua `http://127.0.0.1:8020` xác nhận PostgreSQL/worker khỏe, 20 tài khoản được tạo. Codex CLI 0.163.0 và Claude CLI 2.1.326 trên Windows đều gọi MCP thật thành công. Chính sách runtime là `direct`, không duyệt Telegram hoặc xác nhận lại. Xem [báo cáo hai CLI](qa/mcp-clients-live.json), được ghi trước khi nhập Meta.

Theo yêu cầu tiếp theo, System User token đã được lưu mã hóa trong kho `admin` trên Codespaces, đồng bộ 11 Page và phát hiện 33 video. Đăng nhập thật tự xếp lượt cập nhật nền, không gọi endpoint đồng bộ thủ công. View/bình luận đọc được cho cả 33 video và chia sẻ cho 5 video; số chia sẻ không được Meta trả riêng vẫn giữ null. Không đăng, đặt lịch hoặc thay đổi nội dung Meta trong lượt kiểm tra này. [Báo cáo kiểm tra đăng nhập](qa/admin-meta-login-live.json) chỉ công khai độ đầy đủ và kết quả kiểm tra, không có tên/ID Page, token hoặc tổng tương tác thực tế.

Khi Codespace tự dừng sau 30 phút không hoạt động, chạy `../CONNECT-V2-CODESPACE.bat` trong workspace đã cấu hình, hoặc `python scripts/connect_codespace.py --codespace <name>`. Không dùng Codespaces để hứa lịch đăng chạy 24/7. Thông tin đăng nhập mới và token thử chỉ lưu trong runtime riêng; không đưa lên GitHub. Kiểm tra lại bằng `python scripts/connect_codespace.py --check`.

## Chuyển dữ liệu và vận hành

Gói source hiện tại không chứa database/token/media cũ. Dùng `scripts/migrate_workspace.py` để xem trước, rồi chuyển từng kho sau khi dừng scheduler nguồn và gán rõ seller. Không tự sao chép token DPAPI sang Linux: giải mã trên đúng máy/tài khoản Windows cũ và mã hóa lại bằng khóa v2. Công cụ chuyển đổi từ chối đích có dữ liệu và lịch chưa hoàn tất còn phụ thuộc luồng duyệt ngoài v2.

Sao lưu database, toàn bộ `/data` và khóa mã hóa trước chuyển đổi; thử restore vào môi trường riêng. `GET /healthz` kiểm tra cả PostgreSQL và heartbeat worker. Số liệu phụ thuộc quyền và tốc độ cập nhật của Meta; không đảm bảo khớp tức thời với UI Facebook. Upload hiện giữ kiểm tra container/dung lượng/hash của lõi cũ, chưa có kiểm tra codec và giải mã video bằng FFmpeg. Lỗi đăng chưa rõ kết quả luôn cần xác minh, không tự gửi lại.

### Hàng đợi Reel trên Windows

Trong `server.env`, `PM_PUBLISH_SLOTS` đặt số suất gửi dùng chung (mặc định 4, từ 1 đến 20). `PM_REEL_POLL_SLOTS` đặt số suất kiểm tra Meta dùng chung (mặc định 6, từ 1 đến 30). Worker đọc cấu hình khi khởi động và báo tên biến nếu giá trị sai. Mỗi tài khoản có tối đa hai lượt giữ suất gửi đồng thời. Trạng thái scheduler hiển thị số suất đã cấu hình và số đang sử dụng cho toàn worker.

Để chạy thử chế độ tách bước chờ Meta, đặt danh sách UUID tài khoản dưới dạng mảng JSON trong file riêng `queue-pilot.json` cạnh `PM_VIDEO_MAINTENANCE_FILE`. Worker đọc lại danh sách mỗi vòng quét. Dùng mảng rỗng để các lịch mới quay về chế độ cũ.

Trong `server.env`, `PM_REEL_PROCESSING_WAIT_SECONDS` và `PM_REEL_PUBLICATION_WAIT_SECONDS` đặt hạn chờ riêng cho từng giai đoạn, mặc định mỗi giá trị là 1800 giây. Worker đọc hai biến khi khởi động. Mốc UTC đầu tiên của từng giai đoạn nằm trong checkpoint của lịch. Khi khôi phục, worker dùng tiếp mốc này và mã video đã lưu. Các lần đọc trạng thái cách nhau 5, 10, 15, 30 rồi 60 giây. Khi đến hạn, lượt đang xếp hàng vẫn được đọc trạng thái lần cuối sau khi nhận suất kiểm tra. Nếu Meta chưa xác nhận, lịch chuyển sang `needs_review`. Mỗi lần bấm **Kiểm tra lại** hoặc gọi `pages_reel_verify` mở một khoảng xác minh riêng trong `meta_wait_started_at.publication_manual`, giữ nguyên mốc xuất bản tự động. Nếu worker khởi động lại giữa lượt kiểm tra thủ công, nó tiếp tục đọc đúng video trong khoảng xác minh đó.

Để tổng hợp các lần gửi HTTP của hàng đợi Reel, chạy `python scripts/reel_http_report.py --log-dir <thu_muc_log> --since <ISO_UTC> --until <ISO_UTC>` bằng tài khoản có quyền đọc log. Báo cáo đếm lỗi giới hạn tần suất theo workspace và mã Meta thực trả (gồm 80001, 80004). HTTP 429 thiếu mã Meta được tính vào nhóm 429. Báo cáo cũng đếm các POST theo workspace, request_id, bước start/upload/finish. Một POST được tính khi transport ghi xong phần header, kể cả khi sau đó mất phản hồi. Số liệu chỉ bao phủ các file runtime.log còn lưu của phiên bản có đo lường.

`timings_by_publish_slots` trả số mẫu, trung vị và p90 (hạng gần nhất) theo số suất gửi. `send_wait` cộng thời gian chờ suất chung của từng request trong khoảng báo cáo, sau khi đã lấy khóa Page, nguồn và suất tài khoản. Với `start`, `upload` và `finish`, mỗi mẫu tính từ lúc ghi xong header của POST đến lúc nhận header phản hồi, gồm thời gian truyền nội dung. POST mất phản hồi vẫn được đếm là đã gửi và không góp mẫu thời gian.
