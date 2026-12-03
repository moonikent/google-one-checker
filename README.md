# Moonikent - Check Google One Plan

Ứng dụng Desktop Windows (**file `.exe` chạy độc lập**) tự động quét các **Profile Chrome** và **toàn bộ các mail con (multi-login `u/0`, `u/1`, `u/2`...)** bên trong từng Profile, kiểm tra gói tài khoản tại `https://one.google.com/home?g1_landing_page=1` ở **chế độ chạy ẩn hoàn toàn (không chiếm chuột và màn hình)**.

### Cách mở chương trình
- **Chạy trực tiếp file `.exe`**: Nháy đúp vào **`Moonikent - Check Google One Plan.exe`**.
- **Đóng gói lại file `.exe`** (khi chỉnh sửa mã nguồn Python): Chạy `build_exe.bat`.

### Tính năng chính
1. **👻 Chạy ẩn không chiếm chuột & màn hình**:
   - Khóa chống chiếm cửa sổ tiền cảnh (`LockSetForegroundWindow`) + cửa sổ tàng hình ngoài màn hình (`Alpha = 0`, ẩn khỏi thanh Taskbar) đối với Profile mặc định, hoặc `--headless=new` đối với Profile tùy chỉnh.
2. **📧 Quét cả Profile và toàn bộ Mail con bên trong**:
   - Đọc danh sách `Mail chính (u/0)` & `Mail con #1, #2...` từ `Preferences` và phiên `SignOutOptions` thực tế, định tuyến chuẩn theo `?authuser=<email>`.
3. **Kết quả trả về chính xác cho từng Mail**:
   - **Gói AI hiện tại** & **Gói bộ nhớ** (kèm dung lượng đã sử dụng).
