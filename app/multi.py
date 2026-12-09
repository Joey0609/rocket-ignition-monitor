import json
import hashlib
import re
import threading
import subprocess
import uuid
from datetime import datetime
import urllib.request
import urllib.error
import http.cookiejar
from pathlib import Path

from .core import Monitor, detection_window, validate_roi, validate_stream

ROOT = Path(__file__).resolve().parent.parent
MAX_SOURCES = 10

class MultiMonitor:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.monitors = []
        self.triggered = False
        self.trigger_source = None
        self.link_status = '未登录'
        self.logged_in = False
        self.cookiejar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookiejar))
        self.base = 'http://127.0.0.1:5000'
        self.link_host = '127.0.0.1'
        self.link_port = 5000
        self.preview_host = '120.79.3.2'
        self.link_path = self.store.root / 'multi-link.json'
        try:
            saved_link = json.loads(self.link_path.read_text(encoding='utf-8'))
            if isinstance(saved_link, dict):
                _, port = self._validate_link('127.0.0.1', saved_link.get('port', 0))
                self.link_port = port
                self.base = f'http://127.0.0.1:{port}'
        except (OSError, ValueError):
            pass
        self.generation = 0
        self.control = threading.RLock()
        self.sources = []
        self._scheduler = None
        self._scheduler_stop = threading.Event()
        self._auto_start = True
        self.scheduler_error = None
        self.recordings = {}
        self.recording_dir = ROOT / 'recordings'
        self.roi_path = self.store.root / 'multi-roi.json'
        try:
            self.rois = json.loads(self.roi_path.read_text(encoding='utf-8'))
            if not isinstance(self.rois, dict):
                self.rois = {}
        except (OSError, ValueError):
            self.rois = {}

    @staticmethod
    def _validate_link(host, port):
        if not isinstance(host, str):
            raise ValueError('服务器地址无效')
        host = host.strip()
        if not host or not re.fullmatch(r'[A-Za-z0-9.-]+', host) or host.startswith('.') or host.endswith('.'):
            raise ValueError('服务器地址无效')
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError('端口须在 1 到 65535 之间')
        return host, port

    def set_link_config(self, host, port):
        # Backend countdown connection always uses local loopback 127.0.0.1.
        _, port = self._validate_link('127.0.0.1', port)
        host = '127.0.0.1'
        new_base = f'http://{host}:{port}'
        with self.lock:
            changed = new_base != self.base
            self.link_host = host
            self.link_port = port
            self.base = new_base
            if changed:
                self.logged_in = False
                self.link_status = '未登录'
                self.cookiejar.clear()
        temp = self.link_path.with_suffix('.tmp')
        temp.write_text(json.dumps({'host': host, 'port': port}), encoding='utf-8')
        temp.replace(self.link_path)
        self.store.event('countdown_link_config', host=host, port=port)
        return {'host': host, 'port': port, 'base': new_base}

    def login(self, username, password):
        req = urllib.request.Request(self.base + '/api/admin/login', data=json.dumps({'username': username, 'password': password}).encode(), headers={'Content-Type':'application/json'}, method='POST')
        try:
            with self.opener.open(req, timeout=5) as response:
                result = json.load(response)
            if not result.get('success'):
                raise ValueError(result.get('message', '登录失败'))
            with self.lock:
                self.link_status = '已连接'
                self.logged_in = True
        except Exception as exc:
            with self.lock:
                self.link_status = '登录失败'
                self.logged_in = False
            raise ValueError('倒计时登录失败，请检查账号、密码和服务状态') from exc

    def start(self):
        with self.control:
            self._auto_start = True
            return self._start()

    @staticmethod
    def source_key(url):
        return hashlib.sha256(url.encode('utf-8')).hexdigest()

    def get_sources(self):
        path = ROOT / 'source.txt'
        if not path.exists():
            return []
        lines = [x.strip() for x in path.read_text(encoding='utf-8-sig').splitlines() if x.strip()]
        if len(lines) % 2:
            raise ValueError('视频源配置无效')
        return [{'name': lines[i], 'url': lines[i + 1]} for i in range(0, len(lines), 2)]

    def set_sources(self, items):
        if not isinstance(items, list) or not items or len(items) > MAX_SOURCES:
            raise ValueError(f'拉流服务器数量须在 1 到 {MAX_SOURCES} 个之间')
        cleaned = []
        for idx, item in enumerate(items, 1):
            name = (item.get('name') or '').strip()
            url = (item.get('url') or '').strip()
            if not name or '\n' in name or '\r' in name:
                raise ValueError(f'第 {idx} 路名称不能为空')
            if len(name) > 40:
                raise ValueError(f'第 {idx} 路名称不能超过 40 个字符')
            cleaned.append((name, validate_stream(url)))
        content = '\n'.join(f'{name}\n{url}' for name, url in cleaned) + '\n'
        path = ROOT / 'source.txt'
        temp = path.with_suffix('.tmp')
        temp.write_text(content, encoding='utf-8')
        temp.replace(path)
        self.store.event('sources_saved', count=len(cleaned))
        with self.control:
            if self._auto_start or self.monitors:
                return self._start()
        return self.snapshot()

    def _start(self, enabled_indices=None, active_from=None):
        lines = [x.strip() for x in (ROOT / 'source.txt').read_text(encoding='utf-8-sig').splitlines() if x.strip()]
        if len(lines) % 2 or not lines or len(lines) > MAX_SOURCES * 2:
            raise ValueError('视频源配置无效')
        sources = [(lines[i], validate_stream(lines[i+1])) for i in range(0, len(lines), 2)]
        if enabled_indices is not None and any(i < 0 or i >= len(sources) for i in enabled_indices):
            raise ValueError('画面不存在')
        for index, old_source in enumerate(self.sources):
            if (index >= len(sources) or old_source != sources[index]) and self.recording_status(index)['state'] == 'recording':
                self.stop_recording(index)
                with self.lock:
                    self.recordings.pop(index, None)
        self._stop()
        with self.lock:
            self.generation += 1
            generation = self.generation
            self.triggered = False
            self.trigger_source = None
            self.monitors = []
            self.sources = sources
            self.link_status = '已连接' if self.logged_in else '未登录'
            for index, (name, url) in enumerate(sources):
                monitor = Monitor(self.store)
                monitor.window_managed = True
                # Multi-source dispatch is centralized, never run legacy shell hooks.
                monitor.commands.submit = lambda *args: None
                original = monitor._action
                def action(result, timestamp, name=name, original=original):
                    original(result, timestamp)
                    if result.action == 'confirmed':
                        self.confirm(name, generation)
                monitor._action = action
                self.monitors.append((name, monitor))
                roi = self.rois.get(self.source_key(url))
                override = {'engine_roi': roi} if roi else None
                monitor.start(url, name, True, config_override=override, detection_enabled=enabled_indices is None or index in enabled_indices, active_from=active_from)
        return self.snapshot()

    def tick(self):
        """Keep video streams connected independently of the recognition window."""
        with self.control:
            if self._auto_start and not self.monitors:
                self._start()
        return self.snapshot()


    def start_scheduler(self, interval=0.5):
        if self._scheduler is not None and self._scheduler.is_alive():
            return
        self._scheduler_stop.clear()
        self._scheduler = threading.Thread(
            target=self._scheduler_loop, args=(interval,), daemon=True
        )
        self._scheduler.start()

    def _scheduler_loop(self, interval):
        while not self._scheduler_stop.wait(interval):
            try:
                self.tick()
                with self.lock:
                    self.scheduler_error = None
            except Exception as exc:
                message = str(exc)[:240] or type(exc).__name__
                with self.lock:
                    changed = self.scheduler_error != message
                    self.scheduler_error = message
                if changed:
                    self.store.event('scheduler_error', message=message)

    def shutdown(self):
        self._scheduler_stop.set()
        for index in list(self.recordings):
            if self.recording_status(index)['state'] == 'recording':
                self.stop_recording(index)
        if self._scheduler is not None:
            self._scheduler.join(timeout=2)
            self._scheduler = None

    def confirm(self, name, generation):
        with self.lock:
            window = detection_window(self.store.config)
            if window['enabled'] and window['state'] != 'active':
                return
            if generation != self.generation or self.triggered:
                return
            self.triggered = True
            self.trigger_source = name
            if self.link_status != '已连接':
                self.link_status = '未发送：倒计时未登录'
                self.store.event('countdown_link', source=name, status=self.link_status)
                return
            self.link_status = '发送中'
        threading.Thread(target=self._send, args=(name, generation), daemon=True).start()

    def _send(self, name, generation):
        try:
            req = urllib.request.Request(self.base + '/api/ignition', data=b'{}', headers={'Content-Type':'application/json'}, method='POST')
            with self.opener.open(req, timeout=5) as response:
                result = json.load(response)
            status = '点火指令已接受' if result.get('success') else '发送失败'
        except urllib.error.HTTPError as exc:
            try:
                detail = json.load(exc).get('message', '')
            except Exception:
                detail = ''
            status = '发送失败：' + (detail or str(exc.code))
        except Exception:
            status = '发送失败：倒计时服务不可用'
        with self.lock:
            if generation == self.generation:
                self.link_status = status
        self.store.event('countdown_link', source=name, status=status)

    def stop(self):
        with self.control:
            self._auto_start = False
            for index in list(self.recordings):
                if self.recording_status(index)['state'] == 'recording':
                    self.stop_recording(index)
            return self._stop()

    def _stop(self):
        with self.lock:
            self.generation += 1
            monitors, self.monitors = self.monitors, []
            self.sources = []
        for _, monitor in monitors:
            monitor.stop()
            monitor.commands.close()

    def set_all_detection(self, enabled):
        with self.control:
            if not self.monitors:
                if not enabled:
                    return self.snapshot()
                return self._start()
            with self.lock:
                monitors = [monitor for _, monitor in self.monitors]
            for monitor in monitors:
                monitor.set_detection(enabled)
            return self.snapshot()

    def set_channel(self, index, enabled):
        with self.control:
            if not self.monitors:
                if not enabled:
                    raise ValueError('该画面未在监测')
                self._start(
                    {index}, active_from=detection_window(self.store.config)['start_ts']
                )
                return self.get(index).snapshot()
            with self.lock:
                if not 0 <= index < len(self.monitors):
                    raise ValueError('画面不存在')
                _, monitor = self.monitors[index]
            return monitor.set_detection(enabled)

    def recording_status(self, index):
        with self.lock:
            record = self.recordings.get(index)
            if not record:
                return {'state': 'idle'}
            code = record['process'].poll()
            state = record['state'] if record['state'] != 'recording' else ('recording' if code is None else ('ended' if code == 0 else 'error'))
            return {'state': state, 'filename': record['path'].name, 'error': '录制中断，请检查信号和磁盘' if state == 'error' else None}

    def start_recording(self, index):
        with self.control:
            with self.lock:
                if not 0 <= index < len(self.sources):
                    raise ValueError('画面不存在')
                previous = self.recordings.get(index)
                if previous and previous['process'].poll() is None:
                    raise ValueError('该画面正在录制')
                name, url = self.sources[index]
                monitor = self.monitors[index][1]
            if monitor.snapshot().get('phase') != 'running':
                raise ValueError('当前画面未连接，无法录制')
            self.recording_dir.mkdir(parents=True, exist_ok=True)
            filename = f"channel-{index + 1}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.mkv"
            path = self.recording_dir / filename
            options = ['-rtsp_transport', 'tcp'] if url.startswith(('rtsp://', 'rtsps://')) else []
            try:
                process = subprocess.Popen(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-rw_timeout', '5000000', *options, '-i', url, '-map', '0:v:0', '-map', '0:a?', '-c', 'copy', '-f', 'matroska', '-y', str(path)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                raise ValueError('无法启动录制，请检查 FFmpeg') from exc
            with self.lock:
                self.recordings[index] = {'process': process, 'path': path, 'state': 'recording'}
            self.store.event('recording_started', source=name, filename=filename)
            return self.recording_status(index)

    def stop_recording(self, index):
        with self.control:
            with self.lock:
                record = self.recordings.get(index)
                if not record or record['process'].poll() is not None:
                    raise ValueError('该画面没有正在进行的录制')
                proc = record['process']
            try:
                proc.stdin.write(b'q\n')
                proc.stdin.flush()
                proc.wait(timeout=8)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()
            finally:
                if proc.stdin:
                    proc.stdin.close()
            with self.lock:
                record['state'] = 'ended' if proc.returncode == 0 else 'error'
            self.store.event('recording_stopped', channel=index + 1, filename=record['path'].name, status=record['state'])
            return self.recording_status(index)

    def set_roi(self, index, roi):
        validate_roi(roi)
        with self.control:
            with self.lock:
                if not 0 <= index < len(self.monitors):
                    raise ValueError('该画面未在监测')
                name, monitor = self.monitors[index]
                _, url = self.sources[index]
            override = {'engine_roi': roi}
            monitor.start(url, name, True, config_override=override, detection_enabled=monitor.snapshot().get('detection_enabled', True), active_from=monitor.active_from)
            self.rois[self.source_key(url)] = list(roi)
            temp = self.roi_path.with_suffix('.tmp')
            temp.write_text(json.dumps(self.rois), encoding='utf-8')
            temp.replace(self.roi_path)
            self.store.event('roi_saved', source=name, roi=roi)
        return monitor.snapshot()

    def reset(self):
        with self.control:
            if not self.monitors:
                raise ValueError('请先开始监测')
            # Preserve manually stopped channels while re-arming the shared event.
            enabled = {i for i, (_, m) in enumerate(self.monitors) if m.snapshot().get('detection_enabled', True)}
            return self._start(enabled, active_from=detection_window(self.store.config)['start_ts'] if self.store.config.get('detect_window_enabled') else None)

    def snapshot(self):
        window = detection_window(self.store.config)
        with self.lock:
            monitors = list(self.monitors)
            result = {
                'triggered': self.triggered,
                'trigger_source': self.trigger_source,
                'link_status': self.link_status,
                'link_host': self.link_host,
                'link_port': self.link_port,
                'link_base': self.base,
                'preview_host': self.preview_host,
                'preview_base': f'http://{self.preview_host}:{self.link_port}',
                'running': bool(monitors),
                'window': window,
                'scheduler_error': self.scheduler_error,
                'max_sources': MAX_SOURCES,
                'sources': [{'name': name, 'url': url} for name, url in self.sources],
            }
        result['channels'] = [{'name': name, **monitor.snapshot(), 'recording': self.recording_status(index)} for index, (name, monitor) in enumerate(monitors)]
        return result

    def get(self, index):
        with self.lock:
            return self.monitors[index][1] if 0 <= index < len(self.monitors) else None
