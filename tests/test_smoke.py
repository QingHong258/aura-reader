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
import time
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
    orig_loc_file = srv.DATA_LOCATION_FILE
    srv.STORAGE_CONFIG_FILE = os.path.join(tmp_root, 'storage.json')
    srv.SECRETS_FILE = os.path.join(tmp_root, 'local_secrets', 'secrets.json')
    srv.DATA_LOCATION_FILE = os.path.join(tmp_root, 'local_secrets', 'data_location.json')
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
        import launcher
        assert launcher._is_reader_running(port) is True  # GET probe + POST revive handshake
        print('[PASS] Core HTTP endpoints & launcher revival handshake')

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

        # 3b. Temporary read-only preview (open_path) + one-click promote to library
        fresh_txt = os.path.join(tmp_root, '临时 预览 演示.txt')
        with open(fresh_txt, 'w', encoding='utf-8') as tf:
            tf.write('第一章 预览\n\n这是一段不复制进书库的只读预览正文。')
        before_lib = len(json.loads(urllib.request.urlopen(base + '/api/library').read().decode('utf-8'))['books'])
        oreq1 = urllib.request.Request(
            base + '/api/books/open_path',
            data=json.dumps({'path': fresh_txt}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(oreq1) as or1:
            od1 = json.loads(or1.read().decode('utf-8'))
        tid = od1['book']['id']
        assert od1.get('temporary') is True and tid.startswith('tmp_')
        # Must NOT touch library.json
        after_temp_lib = len(json.loads(urllib.request.urlopen(base + '/api/library').read().decode('utf-8'))['books'])
        assert after_temp_lib == before_lib
        # Reading chapter from temp book works directly from sourcePath
        with urllib.request.urlopen(f'{base}/api/books/{tid}/chapter/0') as tr:
            tch = json.loads(tr.read().decode('utf-8'))['chapter']
        assert '不复制进书库' in tch['html']
        # Promote into real library
        preq = urllib.request.Request(f'{base}/api/books/{tid}/promote', data=b'{}', headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(preq) as pr:
            assert pr.status == 201
            pd = json.loads(pr.read().decode('utf-8'))
        assert pd.get('deduped') is False and not pd['book']['id'].startswith('tmp_')
        after_promote_lib = len(json.loads(urllib.request.urlopen(base + '/api/library').read().decode('utf-8'))['books'])
        assert after_promote_lib == before_lib + 1
        print('[PASS] Temp read-only preview (zero copy) & one-click promote to library')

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

        # Cross-paragraph highlight: persist exact per-block ranges.
        multi_ranges = [
            {'paraIdx': 0, 'startOffset': 2, 'endOffset': 6, 'text': 'Aura'},
            {'paraIdx': 1, 'startOffset': 0, 'endOffset': 7, 'text': 'history'},
        ]
        mreq = urllib.request.Request(
            base + '/api/highlights',
            data=json.dumps({
                'bookId': bid, 'chapterIdx': 0, 'chapterTitle': ch['title'],
                'quote': 'Aura\nhistory', 'ranges': multi_ranges, 'color': 'sage', 'note': '',
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST',
        )
        with urllib.request.urlopen(mreq) as mr:
            multi_item = json.loads(mr.read().decode('utf-8'))['item']
        assert multi_item['paraIdx'] == 0 and multi_item['startOffset'] == 2 and multi_item['endOffset'] == 6
        assert multi_item['ranges'] == multi_ranges
        upgraded_ranges = [
            {'paraIdx': 0, 'startOffset': 0, 'endOffset': 6, 'text': 'Sample'},
            multi_ranges[1],
        ]
        upreq = urllib.request.Request(
            base + f"/api/highlights/{multi_item['id']}",
            data=json.dumps({'ranges': upgraded_ranges}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='PATCH',
        )
        with urllib.request.urlopen(upreq) as ur:
            upgraded = json.loads(ur.read().decode('utf-8'))['item']
        assert upgraded['ranges'] == upgraded_ranges and upgraded['endOffset'] == 6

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
        with urllib.request.urlopen(f'{base}/api/highlights/export?book_id={bid}') as mr:
            md_out = mr.read().decode('utf-8')
            assert 'PDF 原版页 · 页边自由批注' in md_out, 'PDF free-text section missing from Markdown export'
            assert '短批注OK' in md_out, 'Short PDF free-text note missing from Markdown export'
        with urllib.request.urlopen(f'{base}/api/highlights?include_pdf_texts=1') as hr_all:
            all_items = json.loads(hr_all.read().decode('utf-8'))['items']
            assert any(x.get('kind') == 'pdf_text' and x.get('quote') == '短批注OK' for x in all_items), 'PDF free-text missing from global highlights'
        print('[PASS] PDF ink & long-text overflow export verification (+ Markdown & global free-text)')

        # 4d. Per-page revisioned storage, 409 conflict, .bak creation/recovery
        with urllib.request.urlopen(f'{base}/api/books/{bid}/pdf_ink') as ir:
            ink_state = json.loads(ir.read().decode('utf-8'))
        assert ink_state['_revs']['0'] == 1
        page0 = ink_state['pages']['0']
        page0['strokes'].append({
            'id': 's_test_new_002', 'color': '#388be3', 'width': 0.004,
            'points': [[0.2, 0.3], [0.5, 0.6]],
        })
        save2 = urllib.request.Request(
            f'{base}/api/books/{bid}/pdf_ink/page/0',
            data=json.dumps({'baseRev': 1, 'page': page0}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST',
        )
        with urllib.request.urlopen(save2) as sr:
            saved2 = json.loads(sr.read().decode('utf-8'))
        assert saved2['rev'] == 2
        page_fp = srv._ink_page_path(bid, 0)
        assert os.path.isfile(page_fp) and os.path.isfile(page_fp + '.bak')
        stale = urllib.request.Request(
            f'{base}/api/books/{bid}/pdf_ink/page/0',
            data=json.dumps({'baseRev': 1, 'page': {'strokes': [], 'texts': []}}).encode('utf-8'),
            headers={'Content-Type': 'application/json'}, method='POST',
        )
        try:
            urllib.request.urlopen(stale)
            raise AssertionError('Expected HTTP 409 for stale page revision')
        except urllib.error.HTTPError as e:
            assert e.code == 409 and json.loads(e.read().decode('utf-8'))['code'] == 'INK_CONFLICT'
        # Corrupt primary on purpose: reader must restore the previous good .bak.
        with open(page_fp, 'wb') as bad:
            bad.write(b'{broken json')
        with urllib.request.urlopen(f'{base}/api/books/{bid}/pdf_ink') as ir:
            recovered = json.loads(ir.read().decode('utf-8'))
        assert recovered['_revs']['0'] == 1
        assert any(t.get('text', '').endswith('TAIL_MARKER_OK') for t in recovered['pages']['0']['texts'])
        with open(page_fp, 'rb') as rf:
            assert json.loads(rf.read().decode('utf-8'))['rev'] == 1
        print('[PASS] Per-page revisions, 409 conflict & .bak recovery')

        # 4e. Lossless migration of the old whole-book JSON format
        legacy_bid = 'legacybook01'
        legacy_path = os.path.join(srv.PDF_INK_DIR, f'{legacy_bid}.json')
        with open(legacy_path, 'w', encoding='utf-8') as lf:
            json.dump({'pages': {'3': {
                'strokes': [{'color': '#e0455a', 'width': 0.004, 'points': [[0.1, 0.2], [0.3, 0.4]]}],
                'texts': [{'id': 'legacy-text', 'x': 0.2, 'y': 0.2, 'text': '旧批注'}],
            }}}, lf, ensure_ascii=False)
        migrated = srv._get_pdf_ink(legacy_bid)
        assert migrated['_revs']['3'] == 1
        assert migrated['pages']['3']['texts'][0]['text'] == '旧批注'
        assert migrated['pages']['3']['strokes'][0].get('id')
        assert os.path.isfile(srv._ink_page_path(legacy_bid, 3))
        assert not os.path.exists(legacy_path)
        assert os.path.isfile(os.path.join(srv.PDF_INK_DIR, f'{legacy_bid}.legacy-v1.bak'))
        print('[PASS] v1.0.2 monolithic ink lossless migration')

        # 4f. Single PDF free-text delete endpoint (used by homepage global highlights modal)
        del_ft = urllib.request.Request(f'{base}/api/books/{bid}/pdf_ink/text/0/t1', method='DELETE')
        with urllib.request.urlopen(del_ft) as dr:
            del_res = json.loads(dr.read().decode('utf-8'))
        assert del_res.get('deleted') is True and del_res.get('rev') == 2
        with urllib.request.urlopen(f'{base}/api/highlights?include_pdf_texts=1') as hr_after:
            after_items = json.loads(hr_after.read().decode('utf-8'))['items']
            assert not any(x.get('textId') == 't1' for x in after_items)
        print('[PASS] Global PDF free-text single delete endpoint')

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
        srv.DATA_LOCATION_FILE = orig_loc_file
        srv._apply_data_dir(orig_data_dir)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_auto_exit_policy():
    """Missing/stale heartbeats must never kill a page that may still be open."""
    import server as srv
    with srv._LOCK:
        srv._CLIENTS.clear()
        srv._LAST_BYE_TS = 0.0
        srv._RESUME_PENDING_UNTIL = 0.0
        srv._HAS_SEEN_CLIENT = False
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0) is False
    srv.client_ping('c_sleep_test')
    with srv._LOCK:
        srv._CLIENTS['c_sleep_test'] = time.monotonic() - 7200  # simulate a 2h sleep
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0) is False
    srv.client_ping('c_sleep_test')  # page resumes before any exit decision
    srv.client_bye('c_sleep_test')
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0) is False
    with srv._LOCK:
        srv._LAST_BYE_TS -= 4
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0) is True

    # Reopen at second 2.9: launcher revive must cancel shutdown before browser
    # startup, then the new page's first ping completes the handshake.
    srv._LAST_BYE_TS = time.monotonic() - 2.9
    assert srv.server_revive() is True
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0, resume_sec=30.0) is False
    with srv._LOCK:
        srv._RESUME_PENDING_UNTIL = time.monotonic() - 0.01
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0, resume_sec=30.0) is True
    srv.client_ping('c_reloaded')  # first ping completes revival
    assert srv.should_auto_exit(grace_sec=3.0, stale_sec=45.0) is False
    with srv._LOCK:
        srv._CLIENTS.clear()
        srv._LAST_BYE_TS = 0.0
        srv._RESUME_PENDING_UNTIL = 0.0
    print('[PASS] Explicit-goodbye auto-exit, stale-heartbeat safety & reopen revival handshake')


def test_highlights_snapshots_and_fuse():
    import server as srv
    tmp_root = tempfile.mkdtemp(prefix='aura_hl_fuse_')
    orig_data_dir = srv.DATA_DIR
    try:
        srv._apply_data_dir(os.path.join(tmp_root, 'data'))
        # Seed 6 items
        srv._save_highlights({'items': [{'id': f'h{i}'} for i in range(6)]})
        # Perform 12 minor updates -> rolling snapshots must stay <= 10, no fuse triggered
        for step in range(12):
            srv._save_highlights({'items': [{'id': f'h{i}', 'v': step} for i in range(6)]})
        snaps = [fn for fn in os.listdir(srv.BACKUPS_DIR) if fn.startswith('highlights_') and not fn.startswith('highlights_fuse_')]
        fuses = [fn for fn in os.listdir(srv.BACKUPS_DIR) if fn.startswith('highlights_fuse_')]
        assert len(snaps) == 10, f'Expected 10 rolling snapshots, got {len(snaps)}'
        assert len(fuses) == 0, f'Unexpected fuse snapshot: {fuses}'
        # Now drop from 6 items to 2 items (>50% drop) -> fuse must trigger
        srv._save_highlights({'items': [{'id': 'h0'}, {'id': 'h1'}]})
        fuses = [fn for fn in os.listdir(srv.BACKUPS_DIR) if fn.startswith('highlights_fuse_')]
        assert len(fuses) == 1, f'Expected 1 fuse snapshot, got {len(fuses)}'
        with open(os.path.join(srv.BACKUPS_DIR, fuses[0]), 'r', encoding='utf-8') as f:
            saved = json.load(f)
        assert len(saved['items']) == 6
        print('[PASS] Highlights rolling snapshots (max 10) & >50% drop fuse')
    finally:
        srv._apply_data_dir(orig_data_dir)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == '__main__':
    test_dom_ids()
    test_auto_exit_policy()
    test_highlights_snapshots_and_fuse()
    test_end_to_end()
    print('ALL SMOKE TESTS PASSED')
