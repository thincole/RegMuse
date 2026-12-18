# Reg Muse Acc — Local Project Handoff

> Tài liệu bàn giao kỹ thuật cho cấu trúc dự án cục bộ tại `E:\00- Reg MuseAcc` (phiên bản hiện tại trong `version.txt`: `1.0.3`).

## 1. Kiến trúc thư mục & module chính

| File / Thư mục | Vai trò |
|---|---|
| `main.py` | Giao diện Tkinter (`App`): cấu hình, danh sách Gmail (có lọc nguồn, chọn theo khoảng dòng, cột `Đã tạo` cập nhật trực tiếp), thanh trạng thái phiên, nhật ký có mốc `[HH:MM:SS]` và tô xanh dòng hoàn tất. |
| `cli.py` | Giao diện dòng lệnh chạy không cần mở GUI. |
| `config.py` | Định nghĩa `Config` & `DEFAULTS`, đọc/ghi `config.json`, đọc đếm số lượng từ `acc_da_tao.txt` (`read_created_counts`), cơ chế tự dọn file mail thuê sau **2 ngày (48h)** (`RENTAL_MAX_AGE_SECONDS = 2 * 86400`). |
| `sheet.py` | Đồng bộ kết quả lên Google Sheets (`SheetWriter`, dùng `gspread` + `google-auth`), fallback CSV cục bộ (`ket_qua.csv`), đọc danh sách IP đã dùng từ cột G. |
| `browser.py` | Quản lý phiên trình duyệt Playwright (`BrowserSession`, chặn tải media nặng `block_media`, phân tách định dạng proxy `parse_proxy`). |
| `runner.py` | Điều phối đa luồng, quản lý hàng đợi phiên, thống kê `ok / fail / total` và số lượng theo từng email. |
| `webshare.py` | Client REST API v2 của Webshare (kiểm tra gói & băng thông) và chuẩn hóa chuỗi proxy theo template `{cc}` / `{rand}`. |
| `vpn.py` / `wireguard_proxy.py` | Quản lý cấu hình kết nối OpenVPN và WireGuard cục bộ (`wireproxy.exe`). |
| `tools/upload_github.py` & `upload-github.bat` | Tự tăng semver patch trong `version.txt`, commit và push lên nhánh `main` kèm tag `vX.Y.Z`. |
| `tools/update_app.py` & `update.bat` | Kéo bản mới từ GitHub (có fallback tải ZIP nếu máy không cài Git) và giữ nguyên dữ liệu/cấu hình cục bộ. |

## 2. Môi trường & phụ thuộc (`requirements.txt`)

- Python 3.12+ (Windows 10/11).
- Gói cài đặt trong `requirements.txt`:
  - `playwright>=1.49`
  - `requests>=2.31`
  - `curl_cffi>=0.7`
  - `gspread>=6.0`
  - `google-auth>=2.30`
- Khởi chạy nhanh: `Cai_Dat.bat` (cài phụ thuộc), `Chay_Tool_Admin.bat` (chạy quyền Admin khi cần OpenVPN).

## 3. File dữ liệu cục bộ & Quy ước lưu trữ

- **`config.json`**: lưu toàn bộ cấu hình giao diện, API key, đường dẫn file JSON Google Service Account, thông số mạng và danh sách chọn gần nhất.
- **`acc_da_tao.txt`**: định dạng mỗi dòng `gmail|alias|invite_code|YYYY-MM-DD HH:MM:SS` — được `main.py` đọc để hiển thị cột `Đã tạo` và dùng để thống kê sản lượng theo ngày.
- **`ket_qua.csv`**: bản sao cục bộ của bảng kết quả phòng trường hợp Google Sheets tạm mất kết nối.
- **Google Sheet (`accmuse`) — 8 cột chuẩn**:
  - `A`: STT · `B`: Email/Alias · `C`: Mã mời · `D`: Status · `E`: Gmail gốc · `F`: Thời gian (`OK-dd/MM/yyyy HH:mm:ss`) · `G`: Nhãn IP/VPN · `H`: Trạng thái đồng bộ Hub.
- **`logs/run_YYYYMMDD_HHMMSS.log`**: nhật ký theo từng phiên chạy, mỗi dòng có prefix `[HH:MM:SS]`.
- **Chính sách lưu file mail thuê**:
  - Các file `gmail_*.txt` giữ lại trong **48 giờ (2 ngày)**; quá 48 giờ hàm `prune_expired_rentals` tự chuyển sang `*_expired.txt` với nhãn `auto_expired_48h`.
  - Lỗi tạm trong phiên chỉ tạm dừng ở phiên đang chạy, không tự xóa khỏi file `gmail_*.txt`.

## 4. Quy trình phát hành & đồng bộ đa máy

1. **Trước khi đẩy GitHub (rất quan trọng về bảo mật)**:
   - Chạy `git status` để kiểm tra danh sách file sắp commit.
   - Đảm bảo `.gitignore` đang chặn toàn bộ file chứa key/cấu hình cá nhân (`config.json`, `*.json`, `gmail*.txt`, `*_expired.txt`, `logs/`, `wg/`, `ovpn/`, `ket_qua.csv`, `acc_da_tao.txt`, `muse_noise_*`).
   - **Cảnh báo hiện tại**: file `wg.zip` ở thư mục gốc hiện **chưa có trong `.gitignore`** — nên thêm `wg.zip` vào `.gitignore` (hoặc di chuyển khỏi repo) trước khi chạy `upload-github.bat` để tránh đẩy file cấu hình VPN cá nhân lên GitHub.
2. **Kiểm tra nhanh mã nguồn trước khi đẩy**:
   - Biên dịch kiểm tra cú pháp: `python -m py_compile main.py config.py runner.py sheet.py browser.py cli.py`
   - Kiểm tra đồng bộ thuộc tính `self.*` trong class `App` (`main.py`) bằng AST để tránh lỗi `AttributeError` khi bấm nút trên UI.
3. **Đẩy & cập nhật trên máy khác**:
   - Máy chính: chạy `upload-github.bat` → tự tăng `version.txt` và đẩy tag mới.
   - Máy phụ: chạy `update.bat` → cập nhật code mới mà vẫn giữ nguyên `config.json` và dữ liệu cục bộ của từng máy.
