import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser


def _is_reader_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/library', timeout=0.8) as r:
            if r.status != 200:
                return False
        # Reserve/cancel a pending shutdown BEFORE starting the browser.
        # The new page's first ping completes this revival handshake.
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/revive',
            data=b'{}',
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=1.5) as r:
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
    preferred = int(os.environ.get('AURA_PORT', '17865'))
    if _is_reader_running(preferred):
        _open_app_window(f'http://127.0.0.1:{preferred}')
        return

    import server as aura_server
    from http.server import ThreadingHTTPServer

    port = _find_free_port(preferred)
    httpd = ThreadingHTTPServer(('127.0.0.1', port), aura_server.ReaderHandler)
    actual_port = httpd.server_address[1]
    url = f'http://127.0.0.1:{actual_port}'

    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    time.sleep(0.25)
    _open_app_window(url)

    try:
        while t.is_alive():
            t.join(timeout=1.0)
            if aura_server.should_auto_exit():
                httpd.shutdown()
                break
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == '__main__':
    main()
