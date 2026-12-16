# 🚀 Cập nhật RedOne Creative Tool & Extension (v1.7.0)

> **Bản nâng cấp lớn (v1.7.0):** Đồng bộ toàn diện giao thức Google Flow mới nhất, bổ sung **Nano Banana 3 (1K–8K)**, **Chỉnh sửa ảnh trực tiếp bằng AI**, **Bảng chọn ảnh Project Media Picker**, **Chọn Frame Đầu & Cuối riêng từng prompt Video**, và **Gán vai trò `Subject / Scene / Style` theo từng dòng prompt** cho **Tạo Ảnh & Storyboard 2 bước**.

---

### 🌟 Tính năng & Cải tiến nổi bật:

#### 1. 🎬 Tạo Video kiểu Google Flow + Chọn Frame Đầu & Cuối từng Prompt
* **Bố cục cột cấu hình đồng bộ Google Flow**: Nút chọn phân đoạn trực quan (`Text → Video / Ảnh → Video`, `Frames / Ingredients`, `16:9 / 9:16`, `720p / 1080p`, `4s–15s`, `x1–x4`), hiển thị rõ tên Model (`Veo 3.1 - Lite [Lower Priority]`, `Veo 3.1 - Lite`, `Omni 1.2 Flash`) và **tính trước tổng số tín dụng (Credit)** sẽ tiêu tốn.
* **Chọn ảnh Đầu & Cuối (`[Đầu] ↔ [Cuối]`) trên từng dòng prompt** ở chế độ `Frames`: có nút đảo vị trí `↔`, công tắc `Loop video (Đầu = Cuối)`, cho phép trộn lẫn dòng Đầu–Cuối (`nprQif`) và dòng chỉ Frame Đầu (`eb1hJf`) trong cùng 1 lượt chạy.
* **Bảng chọn ảnh dự án 3 cột (Project Media Picker)**: Nạp trực tiếp ảnh đã có từ các dự án RedOne, ảnh trên **Google Flow Project**, ảnh **Đã tải lên**, hoặc tải/kéo-thả ảnh mới từ máy tính.

#### 2. 🎨 Tạo Ảnh & Storyboard 2 Bước — Ảnh Tham Chiếu Gắn Vai Trò `Subject / Scene / Style`
* **Gắn nhiều ảnh tham chiếu riêng cho từng dòng prompt / từng cảnh** (lên tới **14 ảnh** với Nano Banana 3, 10 ảnh với các model khác), tự gộp thông minh `Ảnh chung + Ảnh riêng của dòng`.
* **Gán nhãn vai trò 1-click trên từng ô ảnh (`Subject` · `Scene` · `Style` · `Tự do`)**: Tự sắp xếp thứ tự gửi AI và tự đính kèm chỉ dẫn vai trò theo số thứ tự ảnh (giữ nguyên 100% prompt gốc khi để `Tự do`); đồng thời truyền đúng nhãn vai trò sang Gemini khi viết kịch bản Storyboard.
* **Chế độ Storyboard 2 bước tùy chọn**: *Bước 1* viết/chỉnh sửa danh sách từng phân cảnh & gắn ảnh tham chiếu riêng từng cảnh ➔ *Bước 2* tạo ảnh đồng loạt (vẫn giữ nút **Tạo nhanh 1 bước**).

#### 3. 🪄 Chỉnh Sửa Ảnh Trực Tiếp Bằng AI & Hỗ Trợ Độ Phân Giải `1K / 2K / 4K / 8K`
* **Nano Banana 3 mới** & trình **Chỉnh sửa ảnh trực tiếp bằng AI**: Tự động nhận diện vật thể trên ảnh, **Tách nền PNG trong suốt**, **Đổi màu vật thể**, **Sửa vùng/toàn ảnh bằng mô tả**, **Xóa vật thể**, lịch sử phiên bản và tải trực tiếp 2K / 4K / 8K.
* **Tự động nhận diện gói Google Flow ULTRA** (`nzlxg`) để mở khóa nâng cấp 8K.

#### 4. 🛠️ Sửa Lỗi Quan Trọng & Tối Ưu Hệ Thống
* **Khắc phục triệt để lỗi tải ảnh (`Failed to fetch` CORS)** và **lỗi tải video MP4** trên hạ tầng `/asb/` mới của Google Flow (chuẩn hóa đường dẫn tải ảnh cùng tên miền `=d` và tải video MP4 `=mm,22,15`).
* **Khắc phục lỗi nhảy/trùng nhãn prompt trên thẻ kết quả** khi chạy nhiều luồng song song (`Số luồng >= 2`) bằng cơ chế khóa cứng `item_ids`.
* **Gỡ bỏ hoàn toàn tích hợp Shakker cũ**, tinh gọn mã nguồn nhẹ và sạch hơn.

---

### 📦 Hướng dẫn cập nhật:
- Đối với người dùng đang mở Tool: Bấm **Cài Đặt** ➔ **Kiểm tra cập nhật** ➔ Bấm **Tải xuống & Cài đặt** (khi bản đóng gói Release `v1.7.0` được đăng tải).
- Tool tự động cập nhật đè tại chỗ mà không làm mất dữ liệu cá nhân (`data/`).
