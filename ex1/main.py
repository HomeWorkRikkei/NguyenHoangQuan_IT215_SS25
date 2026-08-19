import os
import uuid
import shutil
import magic
from typing import Annotated
from fastapi import FastAPI, Form, File, UploadFile, HTTPException, status
from pydantic import BaseModel, EmailStr

app = FastAPI(
    title="Recruitment Application Portal",
    description="""
    ## BÁO CÁO PHẦN A, B, C (Đã tích hợp trong code)

    ### PHẦN A: PHÂN TÍCH INPUT/OUTPUT
    - **Form Data**: full_name (str), email (EmailStr), phone (str), position (str).
    - **Files**: cv_file (UploadFile), avatar_file (UploadFile).
    - **Quy tắc**:
      - CV: PDF/DOCX, <= 10MB.
      - Ảnh: JPG/PNG, <= 3MB.
      - Email: Chuẩn định dạng RFC.
      - Trùng lặp: Mỗi candidate (email + position) chỉ nộp 1 lần.
    - **Trạng thái lỗi & Mã lỗi**:
      - 400 Bad Request: Sai định dạng file, vượt dung lượng, email không hợp lệ, trùng hồ sơ.
      - 500 Internal Server Error: Lỗi ghi file server -> Trigger Rollback (xóa sạch file tạm/file dở dang).

    ### PHẦN C: SO SÁNH CÁC PHƯƠNG ÁN LƯU FILE
    | Tiêu chí | Đọc toàn bộ file (Read All) | Ghi theo Chunk (Chunking) | Lưu File Tạm + Chunk (Được chọn) |
    |---|---|---|---|
    | Dễ triển khai | Rất dễ | Trung bình | Trung bình |
    | Mức sử dụng RAM | Rất cao (Tải toàn bộ file lên RAM) | Rất thấp (Chỉ tốn ~1MB/chunk) | Rất thấp |
    | Phù hợp file lớn | Rất kém | Rất tốt | Rất tốt |
    | Kiểm tra kích thước | Muộn (Phải đọc xong hết) | Sớm (Đếm dung lượng khi đọc từng chunk) | Sớm |
    | Xử lý nhiều request | Dễ nghẽn RAM | Tối ưu tài nguyên | Tối ưu tài nguyên |
    | Khả năng Rollback | Phụ thuộc logic code | Khó hơn nếu ghi trực tiếp | Rất dễ (Xóa directory tạm) |
    | Nguy cơ file rác | Cao | Trung bình | Rất thấp (Clear temp dir ở finally) |
    | Độ dễ bảo trì | Dễ | Dễ | Tốt |
    | Hiệu năng | Nhanh với file rất nhỏ | Cao và ổn định | Cao và an toàn |

    **Lý do chọn Giải pháp 3 (File tạm + Chunking):**
    - Tránh OOM (Out of Memory) khi 100+ user upload cùng lúc.
    - Kiểm tra kích thước tức thì ngay khi stream.
    - Rollback cực kỳ an toàn: Lưu vào dir tạm `temp_<uuid>`, nếu 1 file lỗi chỉ cần xóa dir tạm mà không ảnh hưởng storage chính.
    - **Đánh đổi**: Tốn thêm thao tác I/O (move file từ temp sang storage chính).
    - **Tại sao check phần mở rộng chưa đủ?**: Hacker có thể đổi tên file `malware.exe` thành `cv.pdf`. Cần kiểm tra Magic Bytes (MIME type thực sự của nội dung file).
    """
)

# Cấu hình lưu trữ
UPLOAD_DIR = "./uploads"
TEMP_DIR = "./temp"
ALLOWED_CV_MIME = ["application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]
ALLOWED_AVATAR_MIME = ["image/jpeg", "image/png"]
MAX_CV_SIZE = 10 * 1024 * 1024  # 10 MB
MAX_AVATAR_SIZE = 3 * 1024 * 1024  # 3 MB

# Database giả lập trong memory để check trùng hồ sơ (Bẫy 4/Quy tắc)
db_applications = set()

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)


async def save_file_with_validation(file: UploadFile, max_size: int, allowed_mimes: list[str], temp_path: str):
    """Xử lý Bẫy 2 (Size limit via stream) & Bẫy 5 (Magic bytes / Real MIME check)"""
    size = 0
    with open(temp_path, "wb") as buffer:
        while chunk := await file.read(1024 * 1024):  # Đọc từng chunk 1MB (Giải pháp 2 & 3)
            size += len(chunk)
            # Bẫy 2: Ngắt stream ngay lập tức nếu vượt quá dung lượng cho phép
            if size > max_size:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"File '{file.filename}' vượt quá kích thước tối đa ({max_size // (1024*1024)}MB)."
                )
            buffer.write(chunk)

    # Bẫy 5: Kiểm tra MIME type thực tế bằng Magic Bytes chứ không tin phần mở rộng
    mime = magic.from_file(temp_path, mime=True)
    if mime not in allowed_mimes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Nội dung file '{file.filename}' không đúng định dạng cho phép (Phát hiện MIME: {mime})."
        )


@app.post("/api/v1/apply", status_code=status.HTTP_201_CREATED)
async def submit_application(
    full_name: Annotated[str, Form(...)],
    email: Annotated[EmailStr, Form(...)],  # Email validation
    phone: Annotated[str, Form(...)],
    position: Annotated[str, Form(...)],
    cv_file: UploadFile = File(...),
    avatar_file: UploadFile = File(...)
):
    # Check duy nhất: 1 ứng viên / 1 vị trí
    app_key = f"{email.lower()}_{position.lower()}"
    if app_key in db_applications:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bạn đã gửi hồ sơ cho vị trí này rồi."
        )

    # Tạo thư mục tạm riêng biệt cho request này (phục vụ Rollback & Bẫy 3)
    session_id = str(uuid.uuid4())
    session_temp_dir = os.path.join(TEMP_DIR, session_id)
    os.makedirs(session_temp_dir, exist_ok=True)

    # Bẫy 4: Tạo tên file độc nhất bằng UUID để tránh ghi đè trùng tên
    cv_ext = os.path.splitext(cv_file.filename)[1]
    avatar_ext = os.path.splitext(avatar_file.filename)[1]
    
    cv_temp_path = os.path.join(session_temp_dir, f"cv_{uuid.uuid4()}{cv_ext}")
    avatar_temp_path = os.path.join(session_temp_dir, f"avatar_{uuid.uuid4()}{avatar_ext}")

    try:
        # 1. Lưu & Kiểm tra CV
        await save_file_with_validation(cv_file, MAX_CV_SIZE, ALLOWED_CV_MIME, cv_temp_path)
        
        # 2. Lưu & Kiểm tra Avatar (Nếu bước này fail, exception nhảy xuống except để Rollback xóa CV)
        await save_file_with_validation(avatar_file, MAX_AVATAR_SIZE, ALLOWED_AVATAR_MIME, avatar_temp_path)

        # 3. Commit: Di chuyển file từ Temp vào Storage chính khi cả 2 file đều hợp lệ thành công
        final_cv_path = os.path.join(UPLOAD_DIR, os.path.basename(cv_temp_path))
        final_avatar_path = os.path.join(UPLOAD_DIR, os.path.basename(avatar_temp_path))
        
        shutil.move(cv_temp_path, final_cv_path)
        shutil.move(avatar_temp_path, final_avatar_path)

        # Ghi nhận hồ sơ thành công
        db_applications.add(app_key)

        return {
            "status": "success",
            "message": "Nộp hồ sơ thành công!",
            "data": {
                "full_name": full_name,
                "email": email,
                "position": position,
                "cv_path": final_cv_path,
                "avatar_path": final_avatar_path
            }
        }

    except Exception as e:
        # Rollback (Bẫy 3): Lỗi ở bất kỳ đâu sẽ không để lại file rác
        raise e
    finally:
        # Dọn dẹp thư mục tạm dù thành công hay thất bại
        if os.path.exists(session_temp_dir):
            shutil.rmtree(session_temp_dir)