import os
import platform
import subprocess
import time
from pathlib import Path

import socketio
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ── 기본 설정 ──────────────────────────────────────────────────────────────────
ALLOWED_ORIGINS = [
    "http://localhost:9000",
    "http://172.17.4.101",
]

IS_LINUX = platform.system() == "Linux"

METASHAPE_PATH = (
    "/home/tako/Downloads/metashape-pro/metashape.sh"
    if IS_LINUX
    else r"C:\Program Files\Agisoft\Metashape Pro\metashape.exe"
)

BASE_DIR = Path(__file__).parent
POTREE_CONVERTER_PATH = BASE_DIR / ("PotreeConverter" if IS_LINUX else "PotreeConverter.exe")

UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
POTREE_DIR = BASE_DIR / "potree_data"

for d in (UPLOAD_DIR, OUTPUT_DIR, POTREE_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ── Socket.IO + FastAPI 앱 ─────────────────────────────────────────────────────
sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins=ALLOWED_ORIGINS,
)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Potree 정적 파일 서빙
app.mount("/potree_data", StaticFiles(directory=str(POTREE_DIR)), name="potree_data")

# Socket.IO ASGI 앱으로 래핑
combined_app = socketio.ASGIApp(sio, other_asgi_app=app)


# ── Socket.IO 이벤트 ───────────────────────────────────────────────────────────
@sio.event
async def connect(sid, environ):
    print(f"Client connected: {sid}")

@sio.event
async def disconnect(sid):
    print(f"Client disconnected: {sid}")


# ── 요청 모델 ──────────────────────────────────────────────────────────────────
class MetashapeRequest(BaseModel):
    videoFilename: str | None = None
    useUploadedFile: bool = False
    videoPath: str | None = None
    projectPath: str | None = None
    outputPath: str | None = None
    socketId: str | None = None

class PotreeRequest(BaseModel):
    lazFilename: str


# ── 헬스 체크 ──────────────────────────────────────────────────────────────────
def _check_executable(path: Path) -> bool:
    if not IS_LINUX:
        return True
    return os.access(path, os.X_OK)

@app.get("/api/health")
def health():
    return {
        "status": "Server is running",
        "platform": platform.system(),
        "checks": {
            "metashapeExists": Path(METASHAPE_PATH).exists(),
            "metashapeExecutable": _check_executable(Path(METASHAPE_PATH)),
            "potreeExists": POTREE_CONVERTER_PATH.exists(),
            "potreeExecutable": _check_executable(POTREE_CONVERTER_PATH),
            "uploadsDir": UPLOAD_DIR.exists(),
            "outputsDir": OUTPUT_DIR.exists(),
            "potreeDir": POTREE_DIR.exists(),
        },
    }


@app.get("/api/check-potree/{folder}")
def check_potree(folder: str):
    folder_path = POTREE_DIR / folder
    metadata_path = folder_path / "metadata.json"
    result = {
        "folder": folder,
        "folderPath": str(folder_path),
        "folderExists": folder_path.exists(),
        "metadataExists": metadata_path.exists(),
        "potreeDir": str(POTREE_DIR),
    }
    if folder_path.exists():
        result["files"] = os.listdir(folder_path)
    return result


# ── 파일 업로드 ────────────────────────────────────────────────────────────────
ALLOWED_EXTENSIONS = {".mp4", ".avi", ".mov", ".mkv"}

@app.post("/api/upload-video")
async def upload_video(video: UploadFile = File(...)):
    suffix = Path(video.filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only video files are allowed!")

    unique_name = f"{int(time.time() * 1000)}_{video.filename}"
    save_path = UPLOAD_DIR / unique_name

    contents = await video.read()
    save_path.write_bytes(contents)

    return {
        "success": True,
        "message": "File uploaded successfully",
        "file": {
            "filename": unique_name,
            "originalname": video.filename,
            "size": len(contents),
            "path": str(save_path),
        },
    }


# ── Metashape 실행 ─────────────────────────────────────────────────────────────
@app.post("/api/process-metashape")
async def process_metashape(body: MetashapeRequest):
    timestamp = int(time.time() * 1000)

    if body.useUploadedFile and body.videoFilename:
        video_path = UPLOAD_DIR / body.videoFilename
        project_path = OUTPUT_DIR / f"project_{timestamp}.psx"
        output_path = OUTPUT_DIR / f"output_{timestamp}.laz"
    else:
        video_path = Path(body.videoPath) if body.videoPath else UPLOAD_DIR / "test_video.mp4"
        project_path = Path(body.projectPath) if body.projectPath else OUTPUT_DIR / f"project_{timestamp}.psx"
        output_path = Path(body.outputPath) if body.outputPath else OUTPUT_DIR / f"output_{timestamp}.laz"

    print(f"Video path: {video_path}")
    print(f"Output path: {output_path}")

    if not video_path.exists():
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "Video file not found", "videoPath": str(video_path)},
        )

    script_path = BASE_DIR / "metashape_script.py"
    cmd = [METASHAPE_PATH, "-r", str(script_path), str(video_path), str(project_path), str(output_path)]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    output_data, error_data = "", ""

    # stdout 실시간 처리
    for line in proc.stdout:
        output_data += line
        line = line.strip()
        if line.startswith("PROGRESS:"):
            parts = line.split(":")
            if len(parts) >= 3:
                try:
                    progress = int(parts[1])
                    text = ":".join(parts[2:]).strip()
                    if 0 <= progress <= 100:
                        if body.socketId:
                            await sio.emit(
                                "metashape-progress",
                                {"progress": progress, "message": text},
                                to=body.socketId,
                            )
                        print(f"[Progress] {progress}% - {text}")
                except ValueError:
                    pass
        elif line:
            print(f"[Metashape] {line}")
            if body.socketId:
                await sio.emit("metashape-log", {"message": line}, to=body.socketId)

    error_data = proc.stderr.read()
    proc.wait()

    if output_path.exists():
        return {
            "success": True,
            "message": "LAZ Export Complete",
            "outputPath": str(output_path),
            "outputFilename": output_path.name,
            "exitCode": proc.returncode,
            "warning": "Process completed with warnings (ICE error)" if proc.returncode != 0 else None,
        }

    raise HTTPException(
        status_code=500,
        detail={"success": False, "message": "Metashape script failed", "error": error_data, "exitCode": proc.returncode},
    )


# ── Potree 변환 ────────────────────────────────────────────────────────────────
@app.post("/api/convert-to-potree")
def convert_to_potree(body: PotreeRequest):
    laz_path = OUTPUT_DIR / body.lazFilename
    if not laz_path.exists():
        raise HTTPException(status_code=400, detail={"success": False, "message": "LAZ file not found", "lazPath": str(laz_path)})

    timestamp = int(time.time() * 1000)
    potree_output_dir = POTREE_DIR / f"potree_{timestamp}"
    potree_output_dir.mkdir(parents=True, exist_ok=True)

    cmd = [str(POTREE_CONVERTER_PATH), str(laz_path), "-o", str(potree_output_dir)]
    print(f"Running: {' '.join(cmd)}")

    result = subprocess.run(
        cmd,
        cwd=str(POTREE_CONVERTER_PATH.parent),
        capture_output=True,
        text=True,
    )

    if result.returncode == 0:
        metadata_path = potree_output_dir / "metadata.json"
        files = os.listdir(potree_output_dir) if potree_output_dir.exists() else []
        return {
            "success": True,
            "message": "Potree conversion complete",
            "output": result.stdout,
            "outputDir": str(potree_output_dir),
            "files": files,
            "potreeFolder": potree_output_dir.name,
            "hasMetadata": metadata_path.exists(),
            "metadataPath": f"potree_data/{potree_output_dir.name}/metadata.json" if metadata_path.exists() else None,
        }

    raise HTTPException(
        status_code=500,
        detail={"success": False, "message": "Potree conversion failed", "error": result.stderr or "Unknown error", "exitCode": result.returncode},
    )


# ── 파일 다운로드 ──────────────────────────────────────────────────────────────
@app.get("/api/download/{filename}")
def download_file(filename: str):
    file_path = OUTPUT_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=str(file_path), filename=filename)


# ── 진입점 ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    uvicorn.run(combined_app, host="0.0.0.0", port=3001)