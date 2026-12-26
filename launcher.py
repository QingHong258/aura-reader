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


def _pick_cli_book_path() -> str:
    exts = ('.epub', '.pdf', '.txt', '.md', '.markdown')
    for arg in sys.argv[1:]:
        cand = (arg or '').strip().strip('"')
        if cand and os.path.isfile(cand) and os.path.splitext(cand)[1].lower() in exts:
            return os.path.abspath(cand)
    return ''


def _open_file_via_api(port: int, file_path: str) -> str:
    import json
    try:
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/books/open_path',
            data=json.dumps({'path': file_path}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode('utf-8'))
            return (data.get('book') or {}).get('id') or ''
    except Exception:
        return ''


def main():
    cli_book = _pick_cli_book_path()
    preferred = int(os.environ.get('AURA_PORT', '17865'))
    if _is_reader_running(preferred):
        open_id = _open_file_via_api(preferred, cli_book) if cli_book else ''
        suffix = f'/?open={open_id}' if open_id else ''
        _open_app_window(f'http://127.0.0.1:{preferred}{suffix}')
        return

    import server as aura_server
    from http.server import ThreadingHTTPServer

    port = _find_free_port(preferred)
    httpd = ThreadingHTTPServer(('127.0.0.1', port), aura_server.ReaderHandler)
    actual_port = httpd.server_address[1]

    open_id = ''
    if cli_book:
        try:
            res = aura_server._open_temp_book(cli_book)
            open_id = (res.get('book') or {}).get('id') or ''
        except Exception:
            open_id = ''
    suffix = f'/?open={open_id}' if open_id else ''
    url = f'http://127.0.0.1:{actual_port}{suffix}'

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
    finally:
        aura_server.cleanup_temp_cache()


if __name__ == '__main__':
    main()
