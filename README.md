# Reg Muse Acc

Tool tự động đăng ký tài khoản **muse.ai**, lấy **mã mời**, rồi đổi email liên hệ trên
**Meta Accounts Center** sang email `@aptm.io.vn` và xoá gmail gốc. Kết quả được ghi
lên **Google Sheet** (STT / Muse / Mã Mời / Status) và file `ket_qua.csv`.

## 1. Cài đặt

```bat
Cai_Dat.bat
```

Script cài `playwright`, `requests`, `curl_cffi`, `gspread`, `google-auth` và tải Chromium.
Nếu máy đã có sẵn thì bỏ qua được.

## 2. Chuẩn bị

| Thứ cần có | Ghi chú |
|---|---|
| `gmail.txt` | Mỗi dòng 1 gmail, phải là gmail **đã bật chuyển tiếp** về `admin@aptm.io.vn` |
| `service_account.json` | File JSON của Google Service Account, đã được **share quyền Sửa** vào sheet |
| Sheet | Cột A=STT, B=**email @aptm.io.vn đã thay thế**, C=Mã Mời, D=Status, E=**gmail đã dùng để đăng ký** (tool tự tạo tiêu đề nếu sheet trống) |
| Mail server | `https://mail.aptm.io.vn` — API `GET /api/emails?address=...` |

Gmail chuyển tiếp: Gmail → Cài đặt → Chuyển tiếp và POP/IMAP → thêm địa chỉ
`admin@aptm.io.vn` → xác nhận → bật "Chuyển tiếp bản sao thư đến".

## 3. Cấu hình trong tool

Mở `Chay_Tool.bat`, điền:

- **File gmail**: đường dẫn `gmail.txt`.
- **Số tài khoản**: số tài khoản cần tạo trong lượt chạy này.
- **Số luồng**: chạy song song được. OTP trong hòm `admin@aptm.io.vn` được lọc theo đúng gmail của từng luồng (thư chuyển tiếp có sender dạng `<gmail>+caf_=admin=aptm.io.vn@gmail.com`), nên không lẫn mã giữa các acc.
- **Proxy**: mỗi dòng một proxy, hỗ trợ `host:port`, `host:port:user:pass`,
  `user:pass@host:port`, `socks5://...`. Để trống = IP máy.
- **ProtonVPN (.ovpn)** *(thay thế Proxy)*:
  - Mở tool bằng `Chay_Tool_Admin.bat` (cần quyền Administrator để OpenVPN thêm route mạng).
  - Tải các file `.ovpn` từ ProtonVPN (chọn nền tảng Windows, UDP hoặc TCP) bỏ vào thư mục `ovpn/` (hoặc chọn thư mục bất kỳ).
  - Điền **OpenVPN User / Pass** lấy tại *ProtonVPN Account → OpenVPN / IKEv2 username & password* (không phải mật khẩu đăng nhập web).
  - Tích **Dùng ProtonVPN (.ovpn) thay Proxy**, chọn **Đổi IP mỗi (acc)** (mặc định `1` = mỗi tài khoản 1 file `.ovpn`, tự xoay file khác khi lỗi IP). Khi bật VPN tool tự khóa về 1 luồng.
  - Có thể bấm **Test đổi IP** để kiểm tra kết nối trước khi chạy.
- **Google Sheet**: ID sheet (chuỗi trong URL `/d/<ID>/edit`), tên tab (ví dụ `accmuse`),
  file JSON service account.
- **Mail OTP**: giữ mặc định `https://mail.aptm.io.vn`, hòm `admin@aptm.io.vn`,
  domain alias `aptm.io.vn`.
- **Mã giới thiệu quy đổi**: mã của tài khoản chính (ví dụ `BE5FGM`) — mỗi tài khoản mới
  sẽ tự nhập mã này ở bước 6 để nhận 1B token. Để trống nếu chạy kiểu không quy đổi.
- **Muse HTTP (đăng ký)**: bật để đăng ký Muse, xác thực OTP, nhận mã mời và
  quy đổi mã bằng HTTP API (`curl_cffi`) thay cho form Chrome. Chrome/Playwright vẫn
  được dùng cho bước đổi email trên Meta Accounts Center và xuất Noise. Khi gặp
  `registrationBlocked`, tool tự bỏ tunnel WireGuard hiện tại và thử IP khác. Tài khoản
  có sẵn Meta account (trạng thái `ntp_upsell`/`account_selection_required`) được xử lý
  bằng bước `decline-ntp-upsell`; `confirm-otp` trả `auth_meta_session` không có
  `registration_state` (đăng nhập tài khoản đã tồn tại) được chốt bằng `hatch_sess` rồi
  chạy tiếp accept-tos/invite, không đẩy sang Chrome. Nếu HTTP đã có `hatch_sess` nhưng
  kẹt kích hoạt (`accept-tos` 403/checkpoint, không lấy được mã mời), tool nạp cookie
  HTTP vào Chrome và tự hoàn tất bước kích hoạt bằng Playwright. Trạng thái native chưa
  hỗ trợ khác sẽ tự chuyển sang luồng Playwright thay vì báo lỗi. Hiện mặc định **tắt**;
  bật bằng checkbox hoặc CLI `--muse-http`, tắt bằng `--no-muse-http`.

Bấm **LƯU CẤU HÌNH** rồi **BẮT ĐẦU**.

## 4. Luồng chạy từng tài khoản

Khi bật **Muse HTTP**, bước 1–6 chạy qua API native của Muse (bootstrap/restart, OTP,
register-completion, accept-tos, lease-vm, invite, redeem); bước 7–12 vẫn dùng Chrome
để đổi email Meta và xuất Noise.

1. Mở `muse.ai`, nhập gmail trong `gmail.txt`.
2. Lấy mã 6 số từ hòm `admin@aptm.io.vn` (do gmail chuyển tiếp về), điền vào muse.ai.
3. Nếu là tài khoản mới: điền tên tiếng Anh + ngày sinh (năm 1974–1989), bấm **Xác nhận**.
4. Bấm **Tiếp tục** ở trang điều khoản để vào khung chat.
5. Bấm **Mời** → đọc **mã mời** (6 ký tự).
6. **Quy đổi mã** (lấy 1B token): mở **Cài đặt** (icon bánh răng trái dưới) → menu hiện ra →
   bấm **Cài đặt** → mục **Quy đổi mã lời mời** → nhập mã giới thiệu đã cấu hình vào ô
   *Mã lời mời* → **Xác nhận**. Gmail nào đã quy đổi được ghi vào `da_quy_doi.txt`,
   lần chạy sau tự bỏ qua. Nếu không thấy mục đó, tool vẫn giữ tài khoản và chụp ảnh
   `logs/shots/*_redeem.png`.
7. Mở tab `accountscenter.meta.com/account_overview/contact_points`
   (đã đăng nhập sẵn nhờ phiên Muse).
8. **Thêm hoặc chỉnh sửa thông tin liên hệ** → **Thêm thông tin liên hệ mới** →
   **Thêm email** → nhập alias ngẫu nhiên `...@aptm.io.vn`.
9. Lấy mã xác nhận từ hòm alias đó, **Tiếp** để xác nhận.
10. Đặt alias làm liên hệ mặc định (nếu Meta chưa tự đặt).
11. Mở lại danh sách → chọn gmail gốc → **Xóa email** → **Xóa**.
12. Ghi dòng mới lên Google Sheet: `STT | alias@aptm.io.vn | mã mời | Thành công | gmail`.
    Gmail gốc được ghi vào `acc_da_tao.txt` để đối chiếu, và **được giải phóng** để đăng ký acc khác.

## 5. File sinh ra

| File | Nội dung |
|---|---|
| `config.json` | Toàn bộ cấu hình của tool |
| `ket_qua.csv` | Bản sao kết quả ở máy (luôn ghi, kể cả khi Sheet lỗi) |
| `gmail_da_dung.txt` | Gmail đang bận (còn kẹt trong acc Meta). Xong là tool tự xoá khỏi đây để dùng lại |
| `da_quy_doi.txt` | Gmail đã quy đổi mã thành công (lượt sau bỏ qua bước quy đổi) |
| `acc_da_tao.txt` | Lịch sử `gmail | alias@aptm.io.vn | mã mời | thời gian` (dự phòng khi cần đối soát) |
| `logs/shots/` | Ảnh chụp màn hình khi lỗi |
| `logs/states/<gmail>.json` | Phiên đăng nhập đã lưu (dùng để debug lại) |

## 6. Chạy không cần giao diện

```bat
python cli.py --accounts 3 --headless --no-sheet
python cli.py --accounts 1 --show --gmail-file gmail2.txt
```

## 7. Lỗi thường gặp

| Hiện tượng | Nguyên nhân / Cách xử lý |
|---|---|
| `Muse không gửi lại mã` | muse.ai giới hạn tần suất gửi OTP cho email/IP đó. Đổi gmail hoặc đợi 30–60 phút |
| Nhập mã đúng mà vẫn báo `không chính xác hoặc đã hết hạn` nhiều lần | Acc đó bị Muse tạm chặn đăng nhập (thử quá nhiều). Đổi gmail hoặc đợi vài giờ |
| Không thấy mail OTP | Gmail chưa chuyển tiếp về `admin@aptm.io.vn`, hoặc thư nằm trong Spam của admin |
| `Không đăng nhập được Accounts Center` | Phiên Muse chưa kịp đồng bộ; xem ảnh lỗi trong `logs/shots/` |
| `Meta bắt xác nhận người thật (captcha)` | IP/proxy bị đánh dấu. Đổi proxy sạch (residential) hoặc dùng IP máy khác rồi chạy lại |
| `Checkpoint required` rồi hiện trang tải ảnh selfie | Acc đã tồn tại nhưng bị Meta bắt xác minh danh tính. Không tự động vượt được; thay bằng Gmail mới hoặc xử lý xác minh thủ công |
| HTTP Muse báo `accept-tos HTTP 403 {'error': 'Forbidden'}` hoặc `registrationBlocked` khi tạo acc mới | Meta chặn kích hoạt/tạo bằng phiên HTTP. Tool tự đưa phiên `hatch_sess` sang Chrome để hoàn tất kích hoạt; `registrationBlocked` vẫn đổi IP. Nếu Chrome gặp `age_gate` (xác minh tuổi) thì acc đó cần giấy tờ/thẻ/liên kết Facebook-Instagram — không tự vượt được |
| `Meta bắt xác nhận độ tuổi (giấy tờ/thẻ)` | Acc đó bị Meta gắn cờ tuổi, không tự động được. Bỏ gmail đó hoặc vào tay xác minh bằng giấy tờ/thẻ |
| `Bạn hiện không thể tạo tài khoản mới` | Meta chặn tạo tài khoản từ IP/domain đó. Đổi proxy + dùng gmail thật |
| Sheet lỗi `PERMISSION_DENIED` | Chưa share sheet cho email trong file JSON (quyền Sửa) |
| `ws.worksheet` không thấy tab | Tên sheet sai — phải đúng tên tab ở thanh dưới Google Sheet |
| Chromium không mở | Chạy `python -m playwright install chromium` |

## 8. Cấu trúc mã nguồn

```
main.py      giao diện Tkinter
cli.py       chạy dòng lệnh
runner.py    chia luồng, điều phối từng tài khoản
flows.py     thao tác muse.ai + accountscenter.meta.com
muse_native.py  đăng ký Muse + OTP + invite/redeem qua HTTP (curl_cffi)
browser.py   Playwright, proxy, context riêng từng tài khoản
mailbox.py   đọc OTP từ aptm.io.vn
sheet.py     ghi Google Sheet + CSV
names.py     tên tiếng Anh, ngày sinh
config.py    cấu hình, đọc gmail, sổ gmail đã dùng
```
