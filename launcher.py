import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser


def _handle_pick_dir():
    import tkinter as tk
    from tkinter import filedialog

    init_d = sys.argv[2] if len(sys.argv) > 2 else os.getcwd()
    out_file = sys.argv[3] if len(sys.argv) > 3 else ''
    root = tk.Tk()
    root.withdraw()
    root.attributes('-topmost', True)
    chosen = filedialog.askdirectory(initialdir=init_d, title='选择灵光阅读数据目录') or ''
    root.destroy()
    if out_file:
        with open(out_file, 'w', encoding='utf-8') as f:
            f.write(chosen)


def _is_reader_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/library', timeout=0.8) as r:
            return r.status == 200
    except Exception:
        return False


def _find_free_port(preferred: int = 17865) -> int:
    for p in (preferred, *range(17866, 17885)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', p))
                return p
            except OSError:
                continue
    return 0


def _open_app_window(url: str):
    candidates = [
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    ]
    for exe in candidates:
        if os.path.isfile(exe):
            try:
                subprocess.Popen([exe, f'--app={url}', '--window-size=1280,860'])
                return
            except Exception:
                pass
    webbrowser.open(url)


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == '--pick-dir':
        _handle_pick_dir()
        return

    preferred = int(os.environ.get('QINGYE_PORT', '17865'))
    if _is_reader_running(preferred):
        _open_app_window(f'http://127.0.0.1:{preferred}')
        return

    import server as qy_server
    from http.server import ThreadingHTTPServer

    port = _find_free_port(preferred)
    httpd = ThreadingHTTPServer(('127.0.0.1', port), qy_server.ReaderHandler)
    actual_port = httpd.server_address[1]
    url = f'http://127.0.0.1:{actual_port}'

    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    time.sleep(0.25)
    _open_app_window(url)

    try:
        while t.is_alive():
            t.join(timeout=1.0)
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == '__main__':
    main()
