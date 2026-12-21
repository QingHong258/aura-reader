"""Self-contained smoke test suite for Aura Reader (灵光阅读).

Runs against an isolated temporary data directory and ephemeral localhost port,
so it never touches the user's real library or settings.
"""
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pymupdf

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def test_dom_ids():
    html_path = os.path.join(REPO_ROOT, 'static', 'index.html')
    with open(html_path, 'r', encoding='utf-8') as f:
        src = f.read()
    used = set(re.findall(r"\$\('([a-zA-Z0-9_-]+)'\)", src))
    defined = set(re.findall(r'id="([a-zA-Z0-9_-]+)"', src))
    missing = sorted(used - defined)
    assert not missing, f'Missing DOM IDs in index.html: {missing}'
    print(f'[PASS] DOM ID check ({len(used)} IDs verified)')


def test_end_to_end():
    import server as srv

    tmp_root = tempfile.mkdtemp(prefix='aura_test_')
    orig_data_dir = srv.DATA_DIR
    orig_storage_cfg = srv.STORAGE_CONFIG_FILE
    orig_secrets_file = srv.SECRETS_FILE
    srv.STORAGE_CONFIG_FILE = os.path.join(tmp_root, 'storage.json')
    srv.SECRETS_FILE = os.path.join(tmp_root, 'local_secrets', 'secrets.json')
    srv._apply_data_dir(os.path.join(tmp_root, 'data'))
    srv._PARSED_CACHE.clear()

    port = _find_free_port()
    httpd = ThreadingHTTPServer(('127.0.0.1', port), srv.ReaderHandler)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base = f'http://127.0.0.1:{port}'

    tmp_pdf = os.path.join(tmp_root, 'sample.pdf')
    try:
        # 1. Core endpoints
        for path in ('/', '/static/icon.png', '/api/library', '/api/settings', '/api/storage'):
            with urllib.request.urlopen(base + path) as r:
                assert r.status == 200, (path, r.status)
        print('[PASS] Core HTTP endpoints')

        # 1b. Local origin / host / cross-site guard
        for hdrs in (
            {'Host': 'evil.example.com'},
            {'Origin': 'https://evil.example.com'},
            {'Sec-Fetch-Site': 'cross-site'},
        ):
            bad_req = urllib.request.Request(base + '/api/library', headers=hdrs)
            try:
                urllib.request.urlopen(bad_req)
                raise AssertionError(f'Expected 403 for headers {hdrs}')
            except urllib.error.HTTPError as e:
                assert e.code == 403, (hdrs, e.code)
        print('[PASS] Local Host/Origin/Sec-Fetch-Site guard')

        # 2. Storage safety rejection
        for bad_dir in (srv.ROOT, os.path.join(srv.DATA_DIR, 'nested')):
            req = urllib.request.Request(
                base + '/api/storage',
                data=json.dumps({'dataDir': bad_dir}).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            try:
                urllib.request.urlopen(req)
                raise AssertionError(f'Expected 400 for invalid dataDir: {bad_dir}')
            except urllib.error.HTTPError as e:
                assert e.code == 400
        print('[PASS] Storage safety validation')

        # 3. PDF upload (fallback title, lazy chapters, scanned page pill, search, JPEG render)
        doc = pymupdf.open()
        p0 = doc.new_page()
        p0.insert_text((72, 100), 'Sample Chapter', fontsize=18)
        p0.insert_text((72, 140), 'A test sentence about Aura and history.', fontsize=11)
        p1 = doc.new_page()
        p1.draw_rect(pymupdf.Rect(80, 80, 300, 260), color=(0.3, 0.5, 0.4), fill=(0.95, 0.95, 0.95))
        doc.set_metadata({'title': '', 'author': ''})
        doc.save(tmp_pdf)
        doc.close()

        with open(tmp_pdf, 'rb') as f:
            raw = f.read()
        req = urllib.request.Request(
            base + '/api/books/upload',
            data=raw,
            headers={'X-File-Name': urllib.parse.quote('测试书.pdf')},
            method='POST',
        )
        with urllib.request.urlopen(req) as r:
            assert r.status == 201
            book = json.loads(r.read().decode('utf-8'))['book']
        bid = book['id']
        assert book['title'] == '测试书'
        assert book['format'] == 'PDF' and book['pageCount'] == 2

        with urllib.request.urlopen(f'{base}/api/books/{bid}/chapter/0') as r:
            ch = json.loads(r.read().decode('utf-8'))['chapter']
        assert 'data-scan-page="1"' in ch['html']
        assert 'pdf-side-pill' in ch['html']

        with urllib.request.urlopen(f'{base}/api/books/{bid}/search?q=Aura') as r:
            hits = json.loads(r.read().decode('utf-8'))['items']
        assert len(hits) == 1

        with urllib.request.urlopen(f'{base}/api/books/{bid}/pdf_page/0?scale=1.6') as r:
            assert r.headers.get('Content-Type') == 'image/jpeg'
            assert r.read().startswith(b'\xff\xd8\xff')
        print('[PASS] PDF upload, lazy chapter, scan fallback, search & JPEG render')

        # 4. 3-color highlights, page note & Markdown export
        for color, pidx, quote, note in [
            ('blue', 0, 'Aura', '核心概念'),
            ('red', 0, 'history', '摘录'),
            ('amber', -2, '第 2 页 · 页面笔记', '扫描页疑问'),
        ]:
            hreq = urllib.request.Request(
                base + '/api/highlights',
                data=json.dumps({
                    'bookId': bid,
                    'chapterIdx': 0,
                    'chapterTitle': ch['title'],
                    'paraIdx': pidx,
                    'quote': quote,
                    'color': color,
                    'note': note,
                }).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with urllib.request.urlopen(hreq) as hr:
                assert hr.status == 201

        with urllib.request.urlopen(f'{base}/api/highlights/export?book_id={bid}') as r:
            md = r.read().decode('utf-8')
        assert '[重点]' in md and '[摘录]' in md and '[疑问]' in md
        print('[PASS] Highlights, page notes & Markdown export')

        # 4b. API key isolation & masking (never stored in settings.json or returned in plaintext)
        test_key = 'sk-test-secret-1234567890abcd'
        sreq = urllib.request.Request(
            base + '/api/settings',
            data=json.dumps({'aiApiKey': test_key, 'aiModel': 'gpt-4o-mini'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(sreq) as sr:
            s_out = json.loads(sr.read().decode('utf-8'))['settings']
        assert 'aiApiKey' not in s_out
        assert s_out.get('hasApiKey') is True and s_out.get('aiApiKeyMask') == 'sk-t…abcd'
        with open(srv.SETTINGS_FILE, 'r', encoding='utf-8') as sf:
            assert test_key not in sf.read()
        assert srv._get_api_key() == test_key
        print('[PASS] API key isolation & masking')

        # 4c. PDF ink & long-text annotation export verification (re-open PDF to assert no text loss)
        long_note = '灵光长批注测试。' * 160 + 'TAIL_MARKER_OK'
        ink_payload = {
            'pages': {
                '0': {
                    'strokes': [{'color': '#e0455a', 'width': 0.004, 'points': [[0.1, 0.1], [0.4, 0.2]]}],
                    'texts': [
                        {'id': 't1', 'x': 0.1, 'y': 0.25, 'text': '短批注OK', 'color': '#388be3', 'size': 0.02},
                        {'id': 't2', 'x': 0.65, 'y': 0.85, 'text': long_note, 'color': '#22262a', 'size': 0.02},
                    ],
                }
            }
        }
        ireq = urllib.request.Request(
            f'{base}/api/books/{bid}/pdf_ink',
            data=json.dumps(ink_payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        urllib.request.urlopen(ireq).read()
        with urllib.request.urlopen(f'{base}/api/books/{bid}/export_annotated_pdf') as er:
            pdf_out = er.read()
        with pymupdf.open(stream=pdf_out, filetype='pdf') as out_doc:
            full_text = '\n'.join(p.get_text() for p in out_doc)
            assert '短批注OK' in full_text, 'Short Chinese note missing from exported PDF'
            assert 'TAIL_MARKER_OK' in full_text, 'Long overflow note was truncated/lost in exported PDF'
            assert len(out_doc[0].get_drawings()) >= 1, 'Vector stroke missing from exported PDF'
        print('[PASS] PDF ink & long-text overflow export verification')

        # 5. Cascade delete
        urllib.request.urlopen(urllib.request.Request(f'{base}/api/books/{bid}', method='DELETE')).read()
        with urllib.request.urlopen(f'{base}/api/highlights?book_id={bid}') as r:
            assert json.loads(r.read().decode('utf-8'))['items'] == []
        print('[PASS] Cascade delete cleanup')
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.STORAGE_CONFIG_FILE = orig_storage_cfg
        srv.SECRETS_FILE = orig_secrets_file
        srv._apply_data_dir(orig_data_dir)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == '__main__':
    test_dom_ids()
    test_end_to_end()
    print('ALL SMOKE TESTS PASSED')
