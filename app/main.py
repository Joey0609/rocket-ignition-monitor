import asyncio
import contextlib
import json
import os
import secrets
import subprocess
import time
import uuid
from pathlib import Path

from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, model_validator

from .core import (
    DEFAULTS,
    Monitor,
    Store,
    detection_window,
    parse_local_time,
    validate_stream,
    validate_roi,
)
from .multi import MultiMonitor

ROOT = Path(__file__).parent
DATA = Path(os.getenv("DATA_DIR", "./data")).resolve()
DATA.mkdir(parents=True, exist_ok=True)
DATA.chmod(0o700)
UPLOADS = DATA / "uploads"
UPLOADS.mkdir(exist_ok=True)
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "spacelensnb")
store = Store(DATA)
monitor = Monitor(store)
multi = MultiMonitor(store)
sessions = {}
login_attempts = {}


@contextlib.asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(multi.start_scheduler)
    yield
    await asyncio.to_thread(monitor.stop)
    monitor.commands.close()
    await asyncio.to_thread(multi.shutdown)
    await asyncio.to_thread(multi.stop)


app = FastAPI(
    title="Ignition Monitor",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def security(request: Request, call_next):
    if request.url.path.startswith("/api/") or request.url.path == "/preview.mjpg" or request.url.path.startswith("/multi-preview/"):
        if request.url.path not in ("/api/login", "/api/health"):
            if not authorized(
                request.cookies.get("ignition_session"),
                request.headers.get("authorization"),
            ):
                return JSONResponse({"detail": "请先登录"}, status_code=401)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "跨域请求被拒绝"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    frame_sources = " ".join(dict.fromkeys([
        f"http://120.79.3.2:{multi.link_port}",
        "http://120.79.3.2:5000",
        multi.base,
        "http://127.0.0.1:5000",
        "http://localhost:5000",
    ]))
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-src {frame_sources}; frame-ancestors 'none'"
    )
    if request.url.path.startswith("/api/") or request.url.path == "/preview.mjpg" or request.url.path.startswith("/multi-preview/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def authorized(cookie, bearer=None):
    if bearer and bearer.startswith("Bearer "):
        return secrets.compare_digest(bearer[7:].encode(), ADMIN_PASSWORD.encode())
    return cookie in sessions and sessions[cookie] > time.time()


class Login(BaseModel):
    password: str = Field(default="", max_length=256)
    token: str = Field(default="", max_length=256)


@app.post("/api/login")
async def login(body: Login, request: Request):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = [t for t in login_attempts.get(ip, []) if now - t < 60]
    if len(attempts) >= 10:
        raise HTTPException(429, "尝试次数过多，请稍后重试")
    login_attempts[ip] = attempts + [now]
    supplied = body.password or body.token
    if not supplied or not secrets.compare_digest(supplied.encode(), ADMIN_PASSWORD.encode()):
        raise HTTPException(401, "密码不正确")
    for expired in [key for key, expiry in sessions.items() if expiry <= now]:
        sessions.pop(expired, None)
    session = secrets.token_urlsafe(32)
    sessions[session] = now + 86400
    response = JSONResponse({"ok": True})
    response.set_cookie(
        "ignition_session",
        session,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        max_age=86400,
    )
    return response


@app.post("/api/logout")
async def logout(request: Request):
    sessions.pop(request.cookies.get("ignition_session"), None)
    response = JSONResponse({"ok": True})
    response.delete_cookie("ignition_session")
    return response


@app.get("/api/health")
async def health():
    return {"ok": True, "version": "1.1.0"}


@app.get("/api/status")
async def status():
    return monitor.snapshot()


@app.get("/api/events")
async def events():
    return store.events()


@app.get("/api/config")
async def config():
    return store.config


class Config(BaseModel):
    engine_roi: list[float] = Field(
        default=DEFAULTS["engine_roi"], min_length=4, max_length=4
    )
    engine_candidate_threshold: float = Field(default=0.0005, gt=0, le=1)
    engine_strong_threshold: float = Field(default=0.001, gt=0, le=1)
    detect_window_enabled: bool = False
    detect_window_start: str = Field(default="", max_length=32)
    detect_window_end: str = Field(default="", max_length=32)
    commands_enabled: bool = False
    confirm_command: str = Field(default="", max_length=4096)
    retract_command: str = Field(default="", max_length=4096)
    command_timeout: int = Field(default=10, ge=1, le=120)

    @model_validator(mode="after")
    def valid(self):
        validate_roi(self.engine_roi)
        if self.engine_strong_threshold < self.engine_candidate_threshold:
            raise ValueError("strong threshold must be >= candidate threshold")
        if self.detect_window_enabled:
            try:
                start = parse_local_time(self.detect_window_start)
                end = parse_local_time(self.detect_window_end)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            if start is None or end is None:
                raise ValueError("请设置识别时间范围的开始与结束时间")
            if end <= start:
                raise ValueError("识别时间范围的结束时间必须晚于开始时间")
        return self


@app.put("/api/config")
async def save_config(body: Config):
    if monitor.snapshot()["phase"] in ("running", "connecting", "reconnecting"):
        raise HTTPException(409, "请先停止监测再修改配置")
    store.save(body.model_dump())
    store.event("config_saved")
    await asyncio.to_thread(multi.tick)
    return {"ok": True}


class Start(BaseModel):
    kind: str
    url: str = Field(default="", max_length=2048)
    file_id: str = Field(default="", max_length=64)


@app.post("/api/start")
async def start(body: Start):
    if body.kind == "rtmp":
        try:
            source = validate_stream(body.url)
        except ValueError as e:
            raise HTTPException(422, str(e))
        # Never persist embedded credentials or query tokens into events.
        from urllib.parse import urlsplit

        p = urlsplit(source)
        name = f"{p.scheme}://{p.hostname}/…"
    elif body.kind == "file":
        if len(body.file_id) != 32 or any(
            c not in "0123456789abcdef" for c in body.file_id
        ):
            raise HTTPException(422, "无效视频 ID")
        source = str(UPLOADS / (body.file_id + ".media"))
        name = "视频 " + body.file_id[:8]
        if not Path(source).is_file():
            raise HTTPException(404, "视频不存在")
    else:
        raise HTTPException(422, "未知输入类型")
    return await asyncio.to_thread(monitor.start, source, name, body.kind == "rtmp")


@app.post("/api/stop")
async def stop():
    await asyncio.to_thread(monitor.stop)
    return monitor.snapshot()


@app.post("/api/retract")
async def retract():
    try:
        return monitor.retract()
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    file_id = uuid.uuid4().hex
    path = UPLOADS / (file_id + ".media")
    size = 0
    limit = int(os.getenv("MAX_UPLOAD_MB", "4096")) * 1024 * 1024
    try:
        with path.open("wb") as output:
            while data := await file.read(1024 * 1024):
                size += len(data)
                if size > limit:
                    raise HTTPException(413, "视频超过上传大小限制")
                output.write(data)

        def probe():
            return subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                timeout=15,
            )

        result = await asyncio.to_thread(probe)
        if result.returncode or not json.loads(result.stdout).get("streams"):
            raise HTTPException(422, "未找到可解码的视频轨道")
        return {
            "file_id": file_id,
            "name": Path(file.filename or "video").name,
            "bytes": size,
        }
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()


@app.get("/preview.mjpg")
async def preview(request: Request):
    async def frames():
        previous = -1
        while not await request.is_disconnected():
            with monitor.lock:
                jpeg, seq = monitor.jpeg, monitor.frame_id
            if jpeg and seq != previous:
                previous = seq
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode()
                    + b"\r\n\r\n"
                    + jpeg
                    + b"\r\n"
                )
            await asyncio.sleep(0.05)

    return StreamingResponse(
        frames(), media_type="multipart/x-mixed-replace; boundary=frame"
    )


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    origin = ws.headers.get("origin")
    if not authorized(
        ws.cookies.get("ignition_session"), ws.headers.get("authorization")
    ) or (origin and origin.split("://", 1)[-1] != ws.headers.get("host")):
        await ws.close(code=1008)
        return
    await ws.accept()
    last_id = None
    try:
        while True:
            latest = store.events(1)
            event_id = latest[0]["id"] if latest else 0
            payload = {"status": monitor.snapshot()}
            if event_id != last_id:
                payload["events"] = store.events(80)
                last_id = event_id
            await ws.send_json(payload)
            await asyncio.sleep(0.2)
    except (WebSocketDisconnect, RuntimeError):
        pass



class CountdownLogin(BaseModel):
    username: str = Field(max_length=128)
    password: str = Field(max_length=256)

class CountdownConfig(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)

@app.put("/api/multi/link-config")
async def multi_link_config(body: CountdownConfig):
    try:
        return await asyncio.to_thread(multi.set_link_config, body.host, body.port)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/multi/login")
async def multi_login(body: CountdownLogin):
    try:
        await asyncio.to_thread(multi.login, body.username, body.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}

class SourceItem(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=1, max_length=512)

class SourcesUpdate(BaseModel):
    sources: list[SourceItem] = Field(min_length=1, max_length=10)

@app.get("/api/multi/sources")
async def multi_sources_get():
    try:
        return {"sources": multi.get_sources(), "max_sources": 10}
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.put("/api/multi/sources")
async def multi_sources_put(body: SourcesUpdate):
    try:
        return await asyncio.to_thread(
            multi.set_sources,
            [{"name": item.name, "url": item.url} for item in body.sources],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/multi/start")
async def multi_start():
    try:
        return await asyncio.to_thread(multi.start)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/multi/stop")
async def multi_stop():
    await asyncio.to_thread(multi.stop)
    return multi.snapshot()

class ChannelToggle(BaseModel):
    enabled: bool

@app.put("/api/multi/detection")
async def multi_detection(body: ChannelToggle):
    try:
        return await asyncio.to_thread(multi.set_all_detection, body.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.put("/api/multi/channel/{index}")
async def multi_channel(index: int, body: ChannelToggle):
    try:
        return await asyncio.to_thread(multi.set_channel, index, body.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.put('/api/multi/recording/{index}')
async def multi_recording(index: int, body: ChannelToggle):
    try:
        action = multi.start_recording if body.enabled else multi.stop_recording
        return await asyncio.to_thread(action, index)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class ROIUpdate(BaseModel):
    roi: list[float] = Field(min_length=4, max_length=4)

@app.put("/api/multi/roi/{index}")
async def multi_roi(index: int, body: ROIUpdate):
    try:
        return await asyncio.to_thread(multi.set_roi, index, body.roi)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

@app.post("/api/multi/reset")
async def multi_reset():
    try:
        return await asyncio.to_thread(multi.reset)
    except ValueError as exc:
        raise HTTPException(409, str(exc))

class DetectWindow(BaseModel):
    enabled: bool
    start: str = Field(default="", max_length=32)
    end: str = Field(default="", max_length=32)

@app.put("/api/multi/detect-window")
async def multi_detect_window(body: DetectWindow):
    merged = {
        **store.config,
        "detect_window_enabled": body.enabled,
        "detect_window_start": body.start.strip(),
        "detect_window_end": body.end.strip(),
    }
    try:
        saved = Config(**merged).model_dump()
    except ValidationError as exc:
        message = exc.errors()[0].get("msg", "识别时间范围无效")
        raise HTTPException(400, message.removeprefix("Value error, ")) from exc
    store.save(saved)
    store.event(
        "detect_window_saved",
        enabled=saved["detect_window_enabled"],
        start=saved["detect_window_start"],
        end=saved["detect_window_end"],
    )
    snapshot = await asyncio.to_thread(multi.tick) or multi.snapshot()
    return {"ok": True, "window": detection_window(saved), "status": snapshot}

@app.get("/api/multi/status")
async def multi_status():
    return multi.snapshot()

@app.get("/api/multi/frame/{index}")
async def multi_frame(index: int):
    channel = multi.get(index)
    if channel is None:
        return Response(status_code=204)
    with channel.lock:
        jpeg = channel.jpeg if channel.status["phase"] == "running" else None
    return Response(content=jpeg, media_type="image/jpeg") if jpeg else Response(status_code=204)


@app.get("/multi-preview/{index}")
async def multi_preview(index: int, request: Request):
    async def frames():
        previous = None
        while not await request.is_disconnected():
            channel = multi.get(index)
            if channel:
                with channel.lock:
                    jpeg, seq = channel.jpeg, channel.frame_id
                identity = (id(channel), seq)
                if jpeg and identity != previous:
                    previous = identity
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
            await asyncio.sleep(0.1)
    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

@app.get("/")
@app.get("/multi")
async def multi_page():
    return FileResponse(ROOT / "static/multi.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
