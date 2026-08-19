import os
import re
import uuid
import shutil
from datetime import datetime
from typing import Optional, List
from fastapi import FastAPI, Form, File, UploadFile, HTTPException, status, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr

app = FastAPI(title="Smart File Submission Portal - Cổng Nộp Bài Tập")

STORAGE_DIR = "./storage"
TEMP_DIR = "./temp"

# Quy tắc kiểm tra file
ALLOWED_EXTENSIONS = {
    "assignment": [".pdf", ".docx", ".zip"],
    "proof": [".jpg", ".jpeg", ".png", ".pdf"]
}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

# CSDL lưu trữ trong bộ nhớ tạm (In-memory DB)
db_files = {}

os.makedirs(STORAGE_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)


def sanitize_filename(filename: str) -> str:
    """Xử lý tên file chứa ký tự đặc biệt và nhiều dấu chấm"""
    clean_name = os.path.basename(filename)
    clean_name = re.sub(r'[^\w\.-]', '_', clean_name)
    return clean_name


async def validate_and_save_temp(file: UploadFile, doc_type: str, temp_folder: str) -> dict:
    """Kiểm tra và lưu file vào thư mục tạm"""
    if not file.filename or not file.filename.strip():
        raise HTTPException(status_code=400, detail="File upload không có tên hợp lệ.")

    filename = sanitize_filename(file.filename)
    ext = os.path.splitext(filename)[1].lower()

    if ext not in ALLOWED_EXTENSIONS.get(doc_type, []):
        raise HTTPException(
            status_code=400, 
            detail=f"Tệp '{filename}' không đúng định dạng cho loại '{doc_type}'. Cho phép: {ALLOWED_EXTENSIONS.get(doc_type)}"
        )

    temp_path = os.path.join(temp_folder, f"{uuid.uuid4()}{ext}")
    size = 0

    with open(temp_path, "wb") as buffer:
        while chunk := await file.read(1024 * 1024):  # Chunk 1MB
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(status_code=400, detail=f"File '{filename}' vượt quá kích thước 10MB.")
            buffer.write(chunk)

    if size == 0:
        raise HTTPException(status_code=400, detail=f"File '{filename}' là file rỗng.")

    return {
        "original_name": filename,
        "extension": ext,
        "size": size,
        "temp_path": temp_path
    }


@app.post("/files/upload", status_code=status.HTTP_201_CREATED)
async def upload_files(
    full_name: str = Form(...),
    email: EmailStr = Form(...),
    student_id: str = Form(...),
    doc_type: str = Form(...),
    title: str = Form(...),
    description: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    primary_file: UploadFile = File(...),
    secondary_file: UploadFile = File(...)
):
    # Xử lý chuỗi chỉ chứa khoảng trắng
    if not full_name.strip() or not student_id.strip() or not title.strip():
        raise HTTPException(status_code=400, detail="Các trường bắt buộc không được để trống hoặc chỉ chứa khoảng trắng.")

    if doc_type not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Loại tài liệu không tồn tại trên hệ thống.")

    session_id = str(uuid.uuid4())
    session_temp_dir = os.path.join(TEMP_DIR, session_id)
    os.makedirs(session_temp_dir, exist_ok=True)

    try:
        # Kiểm tra và lưu tạm 2 file
        file1_info = await validate_and_save_temp(primary_file, doc_type, session_temp_dir)
        file2_info = await validate_and_save_temp(secondary_file, doc_type, session_temp_dir)

        # Chuyển file chính thức vào storage
        saved_records = []
        for info in [file1_info, file2_info]:
            file_id = str(uuid.uuid4())
            server_filename = f"{file_id}{info['extension']}"
            
            # Tổ chức file theo thư mục logic
            type_dir = os.path.join(STORAGE_DIR, doc_type)
            os.makedirs(type_dir, exist_ok=True)
            
            final_path = os.path.join(type_dir, server_filename)
            shutil.move(info["temp_path"], final_path)

            record = {
                "file_id": file_id,
                "original_name": info["original_name"],
                "server_filename": server_filename,
                "file_size": info["size"],
                "doc_type": doc_type,
                "student_id": student_id.strip(),
                "full_name": full_name.strip(),
                "email": email.strip(),
                "title": title.strip(),
                "description": description.strip() if description else None,
                "note": note.strip() if note else None,
                "path": final_path,
                "uploaded_at": datetime.now().isoformat()
            }
            db_files[file_id] = record
            saved_records.append(record)

        return {"message": "Upload tài liệu thành công!", "files": saved_records}

    except Exception as e:
        raise e
    finally:
        # Rollback: Dọn dẹp folder tạm nếu có lỗi
        if os.path.exists(session_temp_dir):
            shutil.rmtree(session_temp_dir)


@app.get("/files")
async def list_files():
    return list(db_files.values())


@app.get("/files/{file_id}")
async def get_file_info(file_id: str):
    if file_id not in db_files:
        raise HTTPException(status_code=404, detail="Không tìm thấy file.")
    return db_files[file_id]


@app.get("/files/{file_id}/download")
async def download_file(file_id: str):
    if file_id not in db_files:
        raise HTTPException(status_code=404, detail="Không tìm thấy file.")
    
    file_info = db_files[file_id]
    file_path = os.path.abspath(file_info["path"])
    base_storage = os.path.abspath(STORAGE_DIR)

    # Chặn Directory Traversal
    if not file_path.startswith(base_storage):
        raise HTTPException(status_code=403, detail="Không có quyền truy cập file ngoài storage.")

    return FileResponse(path=file_path, filename=file_info["original_name"])


@app.delete("/files/{file_id}")
async def delete_file(file_id: str):
    if file_id not in db_files:
        raise HTTPException(status_code=404, detail="Không tìm thấy file.")

    file_info = db_files[file_id]
    if os.path.exists(file_info["path"]):
        os.remove(file_info["path"])

    del db_files[file_id]
    return {"message": "Xóa file thành công!", "file_id": file_id}


@app.get("/storage/statistics")
async def storage_statistics():
    total_files = len(db_files)
    total_size = sum(item["file_size"] for item in db_files.values())
    
    type_stats = {}
    for item in db_files.values():
        t = item["doc_type"]
        type_stats[t] = type_stats.get(t, 0) + 1

    return {
        "total_files": total_files,
        "total_size_bytes": total_size,
        "total_size_mb": round(total_size / (1024 * 1024), 2),
        "files_by_type": type_stats
    }