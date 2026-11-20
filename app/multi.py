import json
import hashlib
import re
import threading
import urllib.request
import urllib.error
import http.cookiejar
from pathlib import Path

from .core import Monitor, detection_window, validate_stream

ROOT = Path(__file__).resolve().parent.parent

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
        self.link_path = self.store.root / 'multi-link.json'
        try:
            saved_link = json.loads(self.link_path.read_text(encoding='utf-8'))
            if isinstance(saved_link, dict):
                host, port = self._validate_link(saved_link.get('host', ''), saved_link.get('port', 0))
                self.link_host = host
                self.link_port = port
                self.base = f'http://{host}:{port}'
        except (OSError, ValueError):
            pass
        self.generation = 0
        self.control = threading.RLock()
        self.sources = []
        self._scheduler = None
        self._scheduler_stop = threading.Event()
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
        host, port = self._validate_link(host, port)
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
            return self._start()

    @staticmethod
    def source_key(url):
        return hashlib.sha256(url.encode('utf-8')).hexdigest()

    def _start(self, enabled_indices=None, active_from=None):
        lines = [x.strip() for x in (ROOT / 'source.txt').read_text(encoding='utf-8-sig').splitlines() if x.strip()]
        if len(lines) % 2 or not lines or len(lines) > 12:
            raise ValueError('视频源配置无效')
        sources = [(lines[i], validate_stream(lines[i+1])) for i in range(0, len(lines), 2)]
        if enabled_indices is not None and any(i < 0 or i >= len(sources) for i in enabled_indices):
            raise ValueError('画面不存在')
        self.stop()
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
            if not self.monitors:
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
            except Exception:
                pass

    def shutdown(self):
        self._scheduler_stop.set()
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

    def set_roi(self, index, roi):
        x1, y1, x2, y2 = roi
        if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1 and (x2-x1)*(y2-y1) < 0.98):
            raise ValueError('检测区域无效')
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
                'running': bool(monitors),
                'window': window,
            }
        result['channels'] = [{'name': name, **monitor.snapshot()} for name, monitor in monitors]
        return result

    def get(self, index):
        with self.lock:
            return self.monitors[index][1] if 0 <= index < len(self.monitors) else None
