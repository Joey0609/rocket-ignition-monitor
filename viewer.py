import shutil
import subprocess
import threading
import tkinter as tk
from pathlib import Path
from PIL import Image, ImageTk

BASE = Path(__file__).resolve().parent
W, H = 480, 270
BG = '#e9eef2'
INK = '#172b3a'
BLUE = '#075b99'


def read_sources(path):
    lines = [line.strip() for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    return [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)
            if lines[i + 1].lower().startswith(('rtmp://', 'rtmps://'))][:6]


def find_ffmpeg():
    candidates = [BASE / 'ffmpeg.exe', Path(r'D:\PC_Helper\FFmpeg-Full\ffmpeg.exe')]
    found = shutil.which('ffmpeg')
    if found:
        candidates.append(Path(found))
    return next((str(p) for p in candidates if p.is_file()), None)


class Channel:
    def __init__(self, parent, name, url):
        self.url = url
        self.generation = 0
        self.process = None
        self.lock = threading.Lock()
        self.frame = None
        self.state = '等待打开'
        self.panel = tk.Frame(parent, bg='#17242c', highlightbackground='#a7b6c0', highlightthickness=1)
        self.header = tk.Label(self.panel, text=name, font=('Microsoft YaHei UI', 15, 'bold'), bg='#274b60', fg='white', anchor='w', padx=12, pady=5)
        self.header.pack(fill='x')
        self.screen = tk.Label(self.panel, text='等待打开', font=('Microsoft YaHei UI', 15), bg='#17242c', fg='#e2eaf0')
        self.screen.pack(fill='both', expand=True)
        self.photo = None

    def start(self, ffmpeg):
        self.stop()
        self.generation += 1
        generation = self.generation
        self.state = '正在连接…'
        self.frame = None
        self.screen.configure(image='', text=self.state)
        command = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-rw_timeout', '10000000', '-i', self.url,
                   '-an', '-vf', f'fps=8,scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2',
                   '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1']
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, bufsize=0,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError:
            self.state = '无法启动播放器'
            return
        self.process = process
        threading.Thread(target=self.read_frames, args=(process, generation), daemon=True).start()

    def read_frames(self, process, generation):
        size = W * H * 3
        try:
            while self.generation == generation:
                parts = bytearray()
                while len(parts) < size:
                    data = process.stdout.read(size - len(parts))
                    if not data:
                        break
                    parts.extend(data)
                if len(parts) != size:
                    break
                with self.lock:
                    if self.generation == generation:
                        self.frame = bytes(parts)
                        self.state = '播放中'
        except (OSError, ValueError):
            pass
        finally:
            if process.stdout:
                process.stdout.close()
            process.wait()
            with self.lock:
                if self.generation == generation:
                    self.state = '连接断开，请点重新连接'

    def refresh(self):
        with self.lock:
            frame, self.frame = self.frame, None
            state = self.state
        if frame is not None:
            image = Image.frombytes('RGB', (W, H), frame)
            width = max(1, self.screen.winfo_width())
            height = max(1, self.screen.winfo_height())
            image.thumbnail((width, height), Image.Resampling.BILINEAR)
            self.photo = ImageTk.PhotoImage(image)
            self.screen.configure(image=self.photo, text='')
        elif state != '播放中':
            self.screen.configure(image='', text=state)
            self.photo = None

    def stop(self):
        self.generation += 1
        process, self.process = self.process, None
        if process and process.poll() is None:
            process.terminate()
        with self.lock:
            self.frame = None
            self.state = '已停止'


class Viewer:
    def __init__(self, root):
        self.root = root
        self.ffmpeg = find_ffmpeg()
        self.sources = read_sources(BASE / 'source.txt')
        self.channels = []
        root.title('监控画面查看器')
        root.geometry('1440x920')
        root.minsize(750, 520)
        root.configure(bg=BG)
        root.protocol('WM_DELETE_WINDOW', self.close)
        top = tk.Frame(root, bg=BG, padx=16, pady=10)
        top.pack(fill='x')
        tk.Label(top, text='监控画面查看器', font=('Microsoft YaHei UI', 21, 'bold'), bg=BG, fg=INK).pack(side='left')
        tk.Button(top, text='重新连接', command=self.start_all, font=('Microsoft YaHei UI', 14, 'bold'), bg=BLUE, fg='white', activebackground='#064775', activeforeground='white', relief='flat', padx=18, pady=6).pack(side='right')
        tk.Button(top, text='停止画面', command=self.stop_all, font=('Microsoft YaHei UI', 14, 'bold'), bg='#d7e0e6', fg=INK, relief='flat', padx=18, pady=6).pack(side='right', padx=10)
        grid = tk.Frame(root, bg=BG, padx=10, pady=4)
        grid.pack(fill='both', expand=True)
        for col in range(3): grid.columnconfigure(col, weight=1, uniform='cols')
        for row in range(2): grid.rowconfigure(row, weight=1, uniform='rows')
        for i, (name, url) in enumerate(self.sources):
            channel = Channel(grid, name, url)
            channel.panel.grid(row=i // 3, column=i % 3, sticky='nsew', padx=4, pady=4)
            self.channels.append(channel)
        self.notice = tk.StringVar(value='')
        tk.Label(root, textvariable=self.notice, bg=BG, fg='#405766', font=('Microsoft YaHei UI', 12), anchor='w', padx=16, pady=5).pack(fill='x')
        if not self.ffmpeg:
            self.notice.set('找不到 ffmpeg.exe，请将它放在本文件夹或加入 PATH。')
        elif not self.channels:
            self.notice.set('没有找到通道，请检查 source.txt。')
        else:
            self.notice.set('六路同时显示 · 无声音')
            root.after(100, self.start_all)
        root.after(100, self.refresh)

    def start_all(self):
        if self.ffmpeg:
            for channel in self.channels: channel.start(self.ffmpeg)

    def stop_all(self):
        for channel in self.channels: channel.stop()

    def refresh(self):
        for channel in self.channels: channel.refresh()
        self.root.after(100, self.refresh)

    def close(self):
        self.stop_all()
        self.root.destroy()


if __name__ == '__main__':
    root = tk.Tk()
    Viewer(root)
    root.mainloop()
