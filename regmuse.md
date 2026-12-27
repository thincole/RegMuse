# Reg Muse Acc — Báo Cáo Xử Lý Lỗi, Tối Ưu & Cách Ly VPN (`v1.0.35`)

> Ngày cập nhật: 2026-12-27  
> Kho mã nguồn: `https://github.com/thincole/RegMuse`

---

## 1. Phân tích nguyên nhân vụ 10 Gmail chỉ reg được 13 acc (`run_20261227_113207.log`)

Trong phiên chạy ngày 27/12/2026 (11:32 → 11:52), tổng kết 10 Gmail (5 OtpCodeSMS + 5 ShopMailMMO):

| Gmail | Nguồn | Acc OK | Diễn biến thực tế |
|---|---|:---:|---|
| `cpinedaaxell121@gmail.com` | ShopMailMMO | **4** | Đạt đủ 4/4 (ngủ 6h) — mail duy nhất không chạm IP dính checkpoint |
| `williamjones378647@gmail.com` | OtpCodeSMS | **3** | Dính checkpoint ở `wg-HK-50.conf` → `meta_choice` → `welcome` → mất OTP x2 |
| `jih796041@gmail.com` | OtpCodeSMS | **2** | Dính checkpoint ở `wg2-CA-127.conf` → `meta_choice` → `welcome` → mất OTP x2 |
| `zunigaazul99@gmail.com` | OtpCodeSMS | **2** | Treo 4 phút màn Hàn Quốc (`wg-KR-20.conf`) → checkpoint tiếng Anh (`wg-HK-50.conf`) → `welcome` → mất OTP |
| `veletarodriguez74@gmail.com` | ShopMailMMO | **1** | Dính checkpoint ở `wg2-HK-46.conf` → `meta_choice` → `welcome` → mất OTP x2 |
| `nataliedudley17@gmail.com` | ShopMailMMO | **1** | Dính checkpoint ở `wg-HK-50.conf` → `meta_choice` → `welcome` → mất OTP x2 |
| `minervaaranta4@gmail.com` | ShopMailMMO | **0** | Dính checkpoint ngay lượt 1 ở `wg2-HK-46.conf` → `welcome` → mất OTP x2 |
| `dayanekaren089@gmail.com` | OtpCodeSMS | **0** | Dính checkpoint ngay lượt 1 ở `wg2-HK-46.conf` → `welcome` → mất OTP x2 |
| `alvaroelder4260@gmail.com` | ShopMailMMO | **0** | Timeout OTP 60s cả 2 lượt đầu |
| `geagaega11@gmail.com` | OtpCodeSMS | **0** | Timeout OTP 60s cả 2 lượt đầu |

### Kết luận từ 5 log gần nhất
- **32/32 Gmail** sau khi dính `checkpoint` (`Xác nhận bạn là người thật` / `Confirm that you're human`) có tỉ lệ hồi phục **0%**: Meta đã tạo tài khoản lỗi gắn Gmail đó trước khi hiện checkpoint → lượt sau Gmail vào `meta_choice` → bấm *Tạo tài khoản mới* bị `welcome_bounce` → Meta khóa ngầm không gửi OTP nữa.
- **4 lỗi cộng hưởng gây thất thoát 7/10 Gmail:**
  1. `runner.py` vẫn giữ `wg_reusable = True` khi gặp `checkpoint` và `wireguard_proxy.py` chỉ cách ly sau `>= 3` gate → riêng `wg2-HK-46.conf` và `wg-HK-50.conf` được tái dùng liên tục và giết **6/10 Gmail**.
  2. `flows.py` thiếu nhận diện tiếng Anh `"Confirm that you're human"` (khiến `wg-HK-50.conf` treo 4 phút, không bị tính `gate_hit`) và chưa xử lý màn hình điều khoản Hàn Quốc (`Đồng ý với điều khoản và chính sách`).
  3. `wireguard_proxy.py` chưa tính PID của tunnel đang `start()` vào `_own_pids_locked()` → `vpn_budget` nhận nhầm là tiến trình ngoài (`Reg MuseAcc: 3 -> tự điều chỉnh trần còn 3/6 VPN`), ép dồn x2 luồng vào `wg2-HK-46.conf` ngay giây đầu.
  4. Pool chọn sẵn quá nhiều file `.conf` lịch sử `0 OK` hoặc tỉ lệ lỗi cao (`HK`, `KR`, `SA`, `AU`, `MX`, `BE`, `NZ`, `NO`, `QA`...).

---

## 2. Chi tiết các bản sửa lỗi & tối ưu (`v1.0.35`)

### 2.1. Nhận diện màn hình & vượt consent khu vực — `flows.py`
- Bổ sung nhận diện tiếng Anh cho:
  - `checkpoint`: `confirm that you're human`, `confirm you're human`, `confirm you are human`, `help us confirm it's you`.
  - `age_gate`: `confirm your age`, `verify your age`.
  - `birthday`, `disclosure`, nút `Invite` và link mời `Copy referral link` / `Copy invite link`.
- Thêm `handle_terms_consent()` + trạng thái `terms_consent` trong `muse_stage()`, `wait_muse_stage()`, `complete_muse_flow()`: tự động bật công tắc `Đồng ý với tất cả` (hoặc từng mục bắt buộc) và bấm `Tôi đồng ý` / `I agree` cho màn hình điều khoản Hàn Quốc (`KR`).
- Dọn khối `if True:` dư thừa trong `muse_signup()` và dùng `CSS.escape` trong `ensure_default()`.

### 2.2. Cách ly IP xấu ngay & chống tự bóp trần VPN — `wireguard_proxy.py`, `runner.py`, `gmail_pool.py`
- **Cơ chế xử lý IP xấu mới:**
  - `age_gate`: ngắt tunnel ngay (`wg_reusable = False`), cách ly cả phiên và tự bỏ tích khỏi `config.json` nếu `0 OK` phiên.
  - `waitlist` (chặn vùng quốc gia): ngắt tunnel ngay, cách ly cả phiên và tự bỏ tích khỏi `config.json` nếu `0 OK` phiên.
  - `checkpoint`: ngắt tunnel ngay (`wg_reusable = False`), trả Hub kèm cooldown `190s`, cách ly cả phiên ngay phát 1 nếu `0 OK` (hoặc phát 2 nếu trước đó đã từng OK). Không xóa vĩnh viễn khỏi `config.json` để tránh mất các IP ngon chỉ bị đánh dấu tạm theo đợt.
  - Gate khác (`khong the tao tai khoan`...): hạ ngưỡng cách ly từ 3 xuống 2 lần / 0 OK (`MAX_GATE_HITS = 2`).
- **Fix lỗi `vpn_budget` tự đếm nhầm PID đang start:**
  - Thêm `WireGuardTunnel.pid()`, callback `on_spawn` và bảng `_starting_tunnels` trong `WireGuardPool`.
  - `_own_pids_locked()` và `_sync_budget_slots()` tính đủ cả tunnel đang chạy lẫn đang bắt tay; `close_all()` dọn luôn `_starting_tunnels`.
- **Chống dồn x2 luồng khi khởi động:**
  - Tăng `MAX_CONCURRENT_STARTS` lên `4`; khi còn tunnel đang khởi động và chưa mở đủ trần `cap_total`, không cho luồng thứ 2 bám vào IP đang chạy (`ref >= 1`), tránh chết chùm.
- **Bảo vệ vòng lặp Gmail (`gmail_pool.py`) & đọc OTP nhanh hơn (`runner.py`):**
  - Gmail lỡ dính `checkpoint` được đẩy thẳng sang **Tầng 3 (ngủ 6h)** thay vì thử lại sau 15 giây (chấm dứt vòng lặp vô ích `meta_choice → welcome_bounce → timeout OTP x2`).
  - Giảm chu kỳ poll OTP cho 3 nguồn thuê mail xuống `2.0–2.5s` (thay vì `4.0s`) để giảm trượt mã về sát mốc 60s.
- **Tự động lọc danh sách cách ly đa máy (`list_wg_files`):**
  - `list_wg_files()` tự bỏ qua mọi file `.conf` có tên nằm trong `wg/quarantine/`, đảm bảo đồng bộ cả trên máy phụ cập nhật bằng chế độ ZIP (`update.bat` Zero-Git).

### 2.3. Tối ưu I/O & an toàn đa luồng — `noise_export.py`, `sheet.py`, `config.py`
- **`noise_export.py`:**
  - Thêm cache trong RAM theo `(mtime_ns, size)` cho `muse_noise_accounts.json` và `muse_noise_cookies.txt`.
  - Acc mới được nối thẳng vào đuôi mảng JSON (`_append_json_array_record`, chỉ ghi ~4 KB thay vì ghi lại cả file 26 MB) và append 1 dòng vào file `.txt` (chỉ ghi ~2 KB thay vì viết lại 16 MB). Acc cập nhật lại dùng `_atomic_write_json` dạng nén `separators=(",", ":")`.
  - Benchmark thực tế trên bản sao file 26 MB + 16 MB: giảm từ `>1.000 ms` xuống **~9 ms/acc**.
- **`sheet.py`:**
  - Thay vì kéo toàn bộ cột A & C (>11.300 dòng) mỗi lần ghi hoặc lấy mã `Auto Mời`, `SheetWriter` chỉ đọc lát cắt ~85 dòng cuối quanh `_last_row` (`_sync_tail_locked`) và cập nhật chỉ số dòng từ `updatedRange` của `append_row`, kèm cache 3 giây cho `last_invite_code()`. Vẫn đồng bộ STT chính xác giữa 3 máy chạy song song.
- **`config.py`:**
  - Thêm `_RENTAL_FILE_LOCK`, `_USED_FILE_LOCK` và `_atomic_write_lines()` (ghi `.tmp` + `os.replace`) cho toàn bộ hàm ghi/xóa/dọn file `gmail_*.txt`, `gmail_da_dung.txt`, `da_quy_doi.txt`, ngăn race condition khi UI tải lại trùng lúc worker refill/archive.

### 2.4. Vá bug UI & Updater — `main.py`, `tools/update_app.py`
- **`main.py`:**
  - Vá rò rỉ thread nền `_heartbeat_loop` ở nút **Test IP** (`_test_vpn`): luôn gọi `pool.close_all()` trong `finally`.
  - Reset `self._last_refill_seen_len = 0` mỗi khi bấm `BẮT ĐẦU` phiên mới để thanh số dư luôn tự làm mới sau khi tự thuê bù.
  - Sửa `_rent_gmail94`: log đúng đơn giá hiện tại (thay vì cứng `500đ`) và cập nhật badge số dư ngay sau khi thuê xong.
  - Bổ sung import `DailyStatRow` từ `stats`.
- **`tools/update_app.py`:**
  - Bổ sung `otpcodesms_expired.txt` và `otpaptm_expired.txt` vào `PROTECTED_FILE_PATTERNS`; sửa hướng dẫn khởi động thành `Chay_Tool_Admin.bat`.

---

## 3. Danh sách 45 VPN đã cách ly (`wg/quarantine/`)

Toàn bộ 45 file `.conf` dưới đây đã được chuyển từ `wg/` sang `wg/quarantine/` (chi tiết trong `wg/quarantine/quarantine_report.txt`) và bỏ tích khỏi `config.json`:

- **25 file `0 OK` (toàn `age_gate` / `waitlist` / `checkpoint` / `unknown` / lỗi kết nối):**
  `wg-AU-292.conf`, `wg-AU-296.conf`, `wg-AU-328.conf`, `wg-AU-338.conf`, `wg-BE-63.conf`, `wg-BE-67.conf`, `wg-BH-1.conf`, `wg-CA-612.conf`, `wg-CA-943.conf`, `wg-CA-953.conf`, `wg-CH-847.conf`, `wg-JP-442.conf`, `wg-KR-20.conf`, `wg-KR-24.conf`, `wg-LI-9.conf`, `wg-MX-195.conf`, `wg-NO-31.conf`, `wg-NZ-24.conf`, `wg-NZ-45.conf`, `wg-SA-1.conf`, `wg-TW-27.conf`, `wg-US-CA-697.conf`, `wg2-CA-223.conf`, `wg2-CA-623.conf`, `wg2-JP-290.conf`.
- **18 file tỉ lệ OK thấp (< 75%):**
  `wg-CA-206.conf` (25%), `wg-CA-1087.conf` (33%), `wg-HK-50.conf` (33%), `wg-JP-242.conf` (67%), `wg-JP-246.conf` (64%), `wg-JP-313.conf` (60%), `wg-JP-317.conf` (25%), `wg-JP-346.conf` (63%), `wg-JP-413.conf` (63%), `wg-KR-14.conf` (13%), `wg-MX-176.conf` (67%), `wg-NZ-41.conf` (33%), `wg-OM-9.conf` (60%), `wg-QA-40.conf` (64%), `wg-TW-26.conf` (67%), `wg2-CA-191.conf` (63%), `wg2-CA-227.conf` (57%), `wg2-JP-177.conf` (71%).
- **2 file vừa lỗi nặng phiên mới nhất (27/12):**
  `wg2-HK-46.conf` (3 checkpoint liên tiếp), `wg-JP-446.conf` (`age_gate`, 0 OK gần đây).

### Danh sách VPN sạch còn lại đang tích chọn (`37 file`, 80–100% OK)
- **`acc1` (`23 file`):** `wg-ae-32`, `wg-ca-102`, `wg-ca-1035`, `wg-ca-106`, `wg-ca-1068`, `wg-ca-1083`, `wg-ca-112`, `wg-ca-116`, `wg-ca-212`, `wg-ca-216`, `wg-ca-816`, `wg-ca-912`, `wg-ca-947`, `wg-hk-44`, `wg-hk-48`, `wg-jp-203`, `wg-jp-206`, `wg-jp-252`, `wg-jp-342`, `wg-jp-352`, `wg-jp-417`, `wg-kw-2`, `wg-tw-21`.
- **`acc2` (`14 file`):** `wg2-ca-1062`, `wg2-ca-1066`, `wg2-ca-1137`, `wg2-ca-1181`, `wg2-ca-1185`, `wg2-ca-123`, `wg2-ca-1233`, `wg2-ca-127`, `wg2-ca-98`, `wg2-jp-173`, `wg2-jp-190`, `wg2-jp-194`, `wg2-jp-277`, `wg2-jp-75`.

---

## 4. Kiểm chứng

- `python -m py_compile` toàn bộ 22 file `.py`: **PASS (0 lỗi)**.
- Kiểm tra AST thuộc tính `self.*` trên class `App` (`main.py`): **PASS (0 thuộc tính thiếu)**.
- 7 bộ test tự động (`flows.muse_stage` VI/EN + KR consent, `WireGuardPool` PID tracking + chống dồn x2 + cách ly checkpoint/waitlist, `GmailPoolScheduler` Tầng 3 sau checkpoint, `noise_export` nối đuôi JSON/TXT + benchmark ~9 ms trên dữ liệu 26 MB + 16 MB, `SheetWriter` đọc đuôi + `updatedRange`, `config.py` ghi atomic đa luồng): **7/7 PASS**.
