"""Bounded, persisted event dispatch and one-decoder monitoring engine."""

import copy
import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import cv2
import numpy as np

from .engine_glow import EngineGlowPipeline, make_engine_fsm

DEFAULTS = {
    "engine_roi": [0.47, 0.79, 0.55, 0.91],
    "engine_candidate_threshold": 0.0005,
    "engine_strong_threshold": 0.001,
    "detect_window_enabled": False,
    "detect_window_start": "",
    "detect_window_end": "",
    "confirm_command": "",
    "retract_command": "",
    "commands_enabled": False,
    "command_timeout": 10,
}

# Keys from the merged legacy branch; dropped so one recognition path stays.
LEGACY_KEYS = (
    "detector_mode",
    "auto_viewport",
    "roi",
    "candidate_threshold",
    "strong_threshold",
    "min_warm_score",
    "detect_preroll",
)


def parse_local_time(value):
    """Parse an ISO local datetime into an epoch timestamp (None when unset)."""
    from datetime import datetime

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError as exc:
        raise ValueError("时间格式无效，请重新选择") from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def format_local_time(epoch):
    from datetime import datetime

    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%dT%H:%M:%S")


def validate_roi(roi):
    if len(roi) != 4:
        raise ValueError("检测区域坐标无效")
    x1, y1, x2, y2 = roi
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1 and (x2 - x1) * (y2 - y1) < 0.98):
        raise ValueError("检测区域坐标无效")
    if round(x2 * 480) - round(x1 * 480) < 3 or round(y2 * 270) - round(y1 * 270) < 3:
        raise ValueError("检测区域太小，请重新标定")
    return roi


def detection_window(config, now=None):
    """Describe the recognition window and the phase inside it."""
    now = time.time() if now is None else now
    enabled = bool(config.get("detect_window_enabled"))
    try:
        start = parse_local_time(config.get("detect_window_start", ""))
        end = parse_local_time(config.get("detect_window_end", ""))
        if start is not None and end is not None and end <= start:
            start = end = None
    except ValueError:
        start = end = None
    info = {
        "enabled": enabled,
        "start_ts": start,
        "end_ts": end,
        "now": now,
        "start_at": format_local_time(start) if start is not None else "",
        "end_at": format_local_time(end) if end is not None else "",
        "state": "unset",
    }
    if not info["enabled"]:
        return info
    if start is None or end is None:
        info["state"] = "invalid"
        info["error"] = "识别时间范围无效，请重新设置"
        return info
    if now < start:
        info["state"] = "waiting"
    elif now < end:
        info["state"] = "active"
    else:
        info["state"] = "ended"
    return info


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root / "events.sqlite3", check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, data TEXT)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS dispatch (key TEXT PRIMARY KEY, status TEXT, data TEXT)"
        )
        self.db.commit()
        p = self.root / "config.json"
        saved = json.loads(p.read_text()) if p.exists() else {}
        dropped = [key for key in LEGACY_KEYS if key in saved]
        for key in dropped:
            saved.pop(key)
        self.config = DEFAULTS | saved
        if dropped:
            self.save(self.config)
            self.event(
                "config_migrated",
                removed=dropped,
                reason="Merged single recognition path; fixed user ROI and optimal thresholds.",
            )

    def save(self, config):
        with self.lock:
            tmp = self.root / "config.tmp"
            tmp.write_text(json.dumps(config, indent=2))
            tmp.chmod(0o600)
            tmp.replace(self.root / "config.json")
            self.config = copy.deepcopy(config)

    def event(self, kind, **data):
        with self.lock:
            now = time.time()
            cur = self.db.execute(
                "INSERT INTO events(ts,kind,data) VALUES(?,?,?)",
                (now, kind, json.dumps(data)),
            )
            self.db.commit()
            return {"id": cur.lastrowid, "ts": now, "kind": kind, **data}

    def events(self, limit=120):
        with self.lock:
            rows = self.db.execute(
                "SELECT id,ts,kind,data FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                {"id": i, "ts": ts, "kind": k, **json.loads(d)} for i, ts, k, d in rows
            ]


class Commands:
    def __init__(self, store):
        self.store = store
        self.slot = threading.BoundedSemaphore(4)
        self.lock = threading.Lock()
        self.active = set()
        self.closed = False

    def submit(self, job, result, config):
        action = result.action
        if action not in ("confirmed", "retracted") or not config["commands_enabled"]:
            return
        command = config[
            "confirm_command" if action == "confirmed" else "retract_command"
        ]
        if not command.strip():
            return
        key = f"{job}:{result.decision_id}:{action}"
        with self.store.lock:
            try:
                self.store.db.execute(
                    "INSERT INTO dispatch VALUES(?,?,?)", (key, "claimed", "{}")
                )
                self.store.db.commit()
            except sqlite3.IntegrityError:
                return
        if self.closed or not self.slot.acquire(blocking=False):
            self._finish(key, "rejected", error="command queue unavailable")
            return
        threading.Thread(
            target=self._run,
            args=(key, job, result, command, config["command_timeout"]),
            daemon=True,
        ).start()

    def _finish(self, key, status, **data):
        with self.store.lock:
            self.store.db.execute(
                "UPDATE dispatch SET status=?,data=? WHERE key=?",
                (status, json.dumps(data), key),
            )
            self.store.db.commit()
        self.store.event("command", key=key, status=status, **data)

    def _run(self, key, job, result, command, timeout):
        proc = None
        try:
            env = os.environ.copy()
            env.update(
                IGNITION_JOB_ID=job,
                IGNITION_ACTION=result.action,
                IGNITION_DECISION_ID=str(result.decision_id),
            )
            # Admin-authored shell script is intentional. Event fields are environment only.
            chunks = deque(maxlen=8)

            def drain():
                while block := proc.stdout.read(1024):
                    chunks.append(block)

            with self.lock:
                if self.closed:
                    raise RuntimeError("server shutting down")
                proc = subprocess.Popen(
                    ([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command] if os.name == "nt" else ["/bin/sh", "-c", command]),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                self.active.add(proc)
            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                self.kill(proc)
                proc.wait()
            self.kill(proc)
            reader.join(timeout=2)
            proc.stdout.close()
            output = b"".join(chunks)[-8192:].decode(errors="replace")
            self._finish(
                key,
                "timeout"
                if timed_out
                else ("ok" if proc.returncode == 0 else "failed"),
                exit_code=proc.returncode,
                output=output,
            )
        except Exception as e:
            self._finish(key, "failed", error=str(e))
        finally:
            with self.lock:
                self.active.discard(proc)
            self.slot.release()

    @staticmethod
    def kill(proc):
        if os.name == "nt":
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def close(self):
        with self.lock:
            self.closed = True
            for proc in list(self.active):
                self.kill(proc)


class Monitor:
    def __init__(self, store):
        self.store = store
        self.commands = Commands(store)
        self.lock = threading.RLock()
        self.control = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.proc = None
        self.jpeg = None
        self.frame_id = 0
        self.fsm = None
        self.job_config = None
        self.detection_enabled = True
        self.detection_revision = 0
        self.active_from = None
        self.status = {
            "phase": "idle",
            "state": "IDLE",
            "event": None,
            "confirmed_latched": False,
            "frames": 0,
            "source_seconds": 0,
            "score": 0,
            "fps": 0,
            "job_id": None,
            "source_name": "",
            "error": None,
            "decision_id": None,
        }

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.status)

    def stop(self):
        with self.control:
            self._stop()

    def _stop(self):
        self.stop_event.set()
        with self.lock:
            proc = self.proc
        if proc and proc.poll() is None:
            proc.kill()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=8)
        if self.thread and self.thread.is_alive():
            raise RuntimeError("decoder did not stop")
        with self.lock:
            if self.status["phase"] not in ("idle", "ended", "error"):
                self.status.update(phase="stopped", state="STOPPED", event=None, fps=0)

    def set_detection(self, enabled):
        with self.lock:
            if self.detection_enabled != enabled:
                self.detection_enabled = enabled
                self.detection_revision += 1
                self.status.update(detection_enabled=enabled, state='WARMUP' if enabled else 'DETECTION_OFF', event=None, score=0)
            return self.snapshot()

    def start(self, source, name, is_stream=False, config_override=None, detection_enabled=True, active_from=None):
        with self.control:
            self._stop()
            self.stop_event = threading.Event()
            config = copy.deepcopy(self.store.config)
            if config_override:
                config.update(copy.deepcopy(config_override))
            job = uuid.uuid4().hex
            with self.lock:
                self.fsm = make_engine_fsm(
                    config["engine_candidate_threshold"],
                    config["engine_strong_threshold"],
                )
                self.job_config = config
                self.detection_enabled = detection_enabled
                self.active_from = active_from
                self.detection_revision += 1
                self.jpeg = None
                self.frame_id += 1
                self.status = {
                    "phase": "connecting",
                    "active_roi": None,
                    "active_from": active_from,
                    "state": "WARMUP" if detection_enabled else "DETECTION_OFF",
                    "detection_enabled": detection_enabled,
                    "event": None,
                    "confirmed_latched": False,
                    "frames": 0,
                    "source_seconds": 0,
                    "score": 0,
                    "fps": 0,
                    "job_id": job,
                    "source_name": name,
                    "error": None,
                    "decision_id": None,
                }
            self.store.event("started", job_id=job, source_name=name, stream=is_stream)
            self.thread = threading.Thread(
                target=self._run, args=(source, is_stream, job, config), daemon=True
            )
            self.thread.start()
            return self.snapshot()

    def _action(self, result, timestamp):
        if not result.action:
            return
        self.store.event(
            result.action,
            job_id=self.status["job_id"],
            source_seconds=timestamp,
            decision_id=result.decision_id,
            reason=result.reason,
        )
        self.commands.submit(self.status["job_id"], result, self.job_config)

    def retract(self):
        with self.lock:
            if not self.fsm or not self.fsm.confirmed:
                raise ValueError("当前没有可撤销的点火确认")
            t = (self.fsm.last_timestamp or 0) + 0.000001
            result = self.fsm.update(0, t, false_alarm=True)
            self.status.update(
                state=result.state,
                event=result.event,
                decision_id=result.decision_id,
                confirmed_latched=self.fsm.confirmed,
            )
            self._action(result, self.status["source_seconds"])
            return self.snapshot()

    def _run(self, source, is_stream, job, config):
        try:
            validate_roi(config["engine_roi"])
        except (ValueError, TypeError, KeyError) as exc:
            with self.lock:
                self.status.update(phase="error", state="PAUSED", event=None, error=str(exc) or "检测区域无效")
            self.store.event("error", job_id=job, message=str(exc))
            return
        cv2.setNumThreads(1)
        count = 0
        started = time.monotonic()
        last_frame = None
        reconnects = 0
        timestamp = -0.1
        ev = None
        applied_revision = -1
        width, height = 480, 270

        def new_evidence():
            return EngineGlowPipeline(config["engine_roi"])

        while not self.stop_event.is_set():
            ev = new_evidence()
            opts = (
                [
                    "-rw_timeout",
                    "5000000",
                    "-analyzeduration",
                    "300000",
                    "-probesize",
                    "32000",
                ]
                if is_stream
                else ["-re"]
            )
            if is_stream and source.startswith(("rtmp://", "rtmps://")):
                opts += ["-rtmp_buffer", "100", "-rtmp_live", "live"]
            if is_stream and source.startswith(("rtsp://", "rtsps://")):
                opts += ["-rtsp_transport", "tcp"]
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                *opts,
                "-i",
                source,
                "-an",
                "-vf",
                f"fps=10,scale={width}:{height}",
                "-pix_fmt",
                "bgr24",
                "-f",
                "rawvideo",
                "pipe:1",
            ]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
                with self.lock:
                    self.proc = proc
                while not self.stop_event.is_set():
                    frame_size = width * height * 3
                    data = bytearray()
                    while len(data) < frame_size and not self.stop_event.is_set():
                        chunk = proc.stdout.read(frame_size - len(data))
                        if not chunk:
                            break
                        data.extend(chunk)
                    if not data:
                        break
                    if len(data) != frame_size:
                        if self.stop_event.is_set():
                            break
                        raise RuntimeError("incomplete video frame")
                    frame = np.frombuffer(data, np.uint8).reshape(height, width, 3)
                    now = time.monotonic()
                    with self.lock:
                        if self.detection_revision != applied_revision:
                            applied_revision = self.detection_revision
                            ev = new_evidence()
                            if self.detection_enabled:
                                self.fsm = make_engine_fsm(
                                    config["engine_candidate_threshold"],
                                    config["engine_strong_threshold"],
                                )
                        count += 1
                        self.status.update(phase="running", frames=count, source_seconds=round((count - 1) / 10, 1), fps=round(count / max(0.1, now - started), 1), error=None, reconnects=reconnects, analysis_resolution=[width, height])
                        if self.detection_enabled:
                            features = ev.update(frame)
                            score = features["score"]
                            if is_stream and last_frame is not None and now - last_frame > 0.35:
                                timestamp += now - last_frame
                                ev = new_evidence()
                                features["ready"] = False
                            window = detection_window(self.store.config) if getattr(self, 'window_managed', False) else None
                            active = (not window['enabled'] or window['state'] == 'active') if window else (
                                self.active_from is None or time.time() >= self.active_from
                            )
                            timestamp = max(timestamp + 0.1, (self.fsm.last_timestamp or -1) + 0.1)
                            result = self.fsm.update(
                                score,
                                timestamp,
                                features["ready"] and active,
                                False,
                                features["baseline_return"],
                            )
                            self.status.update(
                                state=result.state,
                                event=result.event,
                                confirmed_latched=self.fsm.confirmed,
                                score=score,
                                decision_id=result.decision_id,
                                active_roi=features.get("active_roi", config["engine_roi"]),
                            )
                            self._action(result, (count - 1) / 10)
                        else:
                            self.status.update(state="DETECTION_OFF", event=None, score=0)
                        ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                        if ok:
                            self.jpeg = jpg.tobytes()
                            self.frame_id += 1
                    last_frame = now
                if self.stop_event.is_set() and proc.poll() is None:
                    proc.kill()
                code = proc.wait(timeout=6)
                proc.stdout.close()
                if self.stop_event.is_set():
                    break
                if not is_stream:
                    if code:
                        raise RuntimeError("视频解码失败，请检查媒体格式")
                    with self.lock:
                        self.status.update(phase="ended", fps=0)
                    self.store.event("ended", job_id=job, frames=count)
                    return
                reconnects += 1
                with self.lock:
                    self.status.update(
                        phase="reconnecting",
                        state="PAUSED",
                        event=None,
                        fps=0,
                        error="信号断开，正在重连",
                    )
                self.store.event("reconnecting", job_id=job, attempt=reconnects)
                if self.stop_event.wait(min(10, 2 * reconnects)):
                    break
            except Exception as e:
                if self.stop_event.is_set():
                    break
                with self.lock:
                    self.status.update(
                        phase="error", event=None, fps=0, error=str(e)[:240]
                    )
                self.store.event("error", job_id=job, message=str(e)[:240])
                return
            finally:
                with self.lock:
                    p = self.proc
                    self.proc = None
                if p and p.poll() is None:
                    p.kill()
                    p.wait()
        with self.lock:
            self.status.update(phase="stopped", state="STOPPED", event=None, fps=0)


def validate_stream(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("rtmp", "rtmps", "rtsp", "rtsps")
        or not parsed.hostname
        or any(c.isspace() for c in url)
    ):
        raise ValueError("请输入有效的 RTMP / RTSP 流地址")
    return url
