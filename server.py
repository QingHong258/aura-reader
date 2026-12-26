import asyncio
from collections import OrderedDict
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import edge_tts
from parsers import parse_book, parse_pdf_chapter

APP_VERSION = '1.0.5'
GITHUB_REPO = 'QingHong258/aura-reader'

if getattr(sys, 'frozen', False):
    ROOT = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE_DIR = getattr(sys, '_MEIPASS', ROOT)
else:
    ROOT = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = ROOT

STATIC_DIR = os.path.join(BUNDLE_DIR, 'static')
DEFAULT_DATA_DIR = os.path.join(ROOT, 'data')
STORAGE_CONFIG_FILE = os.path.join(ROOT, 'storage.json')

DATA_DIR = DEFAULT_DATA_DIR
BOOKS_DIR = os.path.join(DATA_DIR, 'books')
COVERS_DIR = os.path.join(DATA_DIR, 'covers')
TTS_CACHE_DIR = os.path.join(DATA_DIR, 'tts_cache')
PDF_CACHE_DIR = os.path.join(DATA_DIR, 'pdf_cache')
PDF_INK_DIR = os.path.join(DATA_DIR, 'pdf_ink')
BACKUPS_DIR = os.path.join(DATA_DIR, 'backups')
LIBRARY_FILE = os.path.join(DATA_DIR, 'library.json')
HIGHLIGHTS_FILE = os.path.join(DATA_DIR, 'highlights.json')
SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')


def _apply_data_dir(target_dir: str):
    global DATA_DIR, BOOKS_DIR, COVERS_DIR, TTS_CACHE_DIR, PDF_CACHE_DIR, PDF_INK_DIR, BACKUPS_DIR
    global LIBRARY_FILE, HIGHLIGHTS_FILE, SETTINGS_FILE
    DATA_DIR = os.path.abspath(target_dir)
    BOOKS_DIR = os.path.join(DATA_DIR, 'books')
    COVERS_DIR = os.path.join(DATA_DIR, 'covers')
    TTS_CACHE_DIR = os.path.join(DATA_DIR, 'tts_cache')
    PDF_CACHE_DIR = os.path.join(DATA_DIR, 'pdf_cache')
    PDF_INK_DIR = os.path.join(DATA_DIR, 'pdf_ink')
    BACKUPS_DIR = os.path.join(DATA_DIR, 'backups')
    LIBRARY_FILE = os.path.join(DATA_DIR, 'library.json')
    HIGHLIGHTS_FILE = os.path.join(DATA_DIR, 'highlights.json')
    SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')
    for d in (STATIC_DIR, DATA_DIR, BOOKS_DIR, COVERS_DIR, TTS_CACHE_DIR, PDF_CACHE_DIR, PDF_INK_DIR, BACKUPS_DIR):
        os.makedirs(d, exist_ok=True)


def _default_data_location_file() -> str:
    override = os.environ.get('AURA_DATA_LOCATION_FILE')
    if override:
        return os.path.abspath(override)
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
        return os.path.join(base, 'AuraReader', 'data_location.json')
    return os.path.join(os.path.expanduser('~'), '.config', 'aura-reader', 'data_location.json')


DATA_LOCATION_FILE = _default_data_location_file()


def _record_data_location(target_dir: str):
    if not target_dir or not os.path.isabs(target_dir):
        return
    try:
        os.makedirs(os.path.dirname(DATA_LOCATION_FILE), exist_ok=True)
        tmp = DATA_LOCATION_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'dataDir': os.path.abspath(target_dir)}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_LOCATION_FILE)
    except Exception:
        pass


def cleanup_temp_cache(tid: str = ''):
    """Remove temporary read-only preview caches without touching real library caches."""
    if not os.path.isdir(PDF_CACHE_DIR):
        return
    if tid:
        target = os.path.join(PDF_CACHE_DIR, tid)
        if tid.startswith('tmp_') and os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        return
    for name in os.listdir(PDF_CACHE_DIR):
        if name.startswith('tmp_') or name == '_tmp_covers':
            p = os.path.join(PDF_CACHE_DIR, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)


def _init_storage():
    chosen = None
    if os.path.isfile(STORAGE_CONFIG_FILE):
        try:
            with open(STORAGE_CONFIG_FILE, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            cand = (cfg.get('dataDir') or '').strip()
            if cand and os.path.isabs(cand):
                chosen = cand
        except Exception:
            pass
    if not chosen and os.path.isfile(os.path.join(DEFAULT_DATA_DIR, 'library.json')):
        chosen = DEFAULT_DATA_DIR
    if not chosen and os.path.isfile(DATA_LOCATION_FILE):
        try:
            with open(DATA_LOCATION_FILE, 'r', encoding='utf-8') as f:
                loc = json.load(f)
            cand = (loc.get('dataDir') or '').strip()
            if cand and os.path.isabs(cand) and os.path.isdir(cand):
                chosen = cand
        except Exception:
            pass
    if not chosen:
        chosen = DEFAULT_DATA_DIR
    _apply_data_dir(chosen)
    cleanup_temp_cache()
    if os.path.isfile(os.path.join(DATA_DIR, 'library.json')):
        _record_data_location(DATA_DIR)


_init_storage()

_LOCK = threading.RLock()
_PARSED_CACHE = OrderedDict()  # book_id -> parsed dict (LRU, max 3 books)
_PARSED_CACHE_MAX = 3
_TEMP_BOOKS = OrderedDict()    # tmp_id -> meta dict (in-memory read-only preview, never copied)
_TEMP_BOOKS_MAX = 10
_CLIENTS = {}          # client_id -> last_ping_monotonic
_HAS_SEEN_CLIENT = False
_LAST_BYE_TS = 0.0
_RESUME_PENDING_UNTIL = 0.0  # launcher revived server, waiting for new page ping


def client_ping(cid: str):
    global _HAS_SEEN_CLIENT, _LAST_BYE_TS, _RESUME_PENDING_UNTIL
    now = time.monotonic()
    with _LOCK:
        _HAS_SEEN_CLIENT = True
        _CLIENTS[cid or 'default'] = now
        # A live page supersedes any earlier goodbye (reload / sleep-resume race).
        _LAST_BYE_TS = 0.0
        _RESUME_PENDING_UNTIL = 0.0


def client_bye(cid: str):
    global _LAST_BYE_TS
    now = time.monotonic()
    with _LOCK:
        _CLIENTS.pop(cid or 'default', None)
        _LAST_BYE_TS = now


def server_revive() -> bool:
    """Cancel pending shutdown or reserve a short window for the new page.

    The launcher calls this before opening the browser window, closing the
    race where a reconnect arrives at second 9.9 but the browser process
    needs longer than the remaining grace period to send its first ping.
    """
    global _LAST_BYE_TS, _RESUME_PENDING_UNTIL
    with _LOCK:
        _LAST_BYE_TS = 0.0
        _RESUME_PENDING_UNTIL = time.monotonic() + 30.0
        return True


def should_auto_exit(grace_sec: float = 3.0, stale_sec: float = 300.0,
                     resume_sec: float = 30.0) -> bool:
    """Only an explicit goodbye may stop the backend.

    Stale heartbeats are pruned so a later normal close can still clean up,
    but a missing heartbeat alone NEVER kills a backend that may still be
    serving an open page (sleep/minimise timer throttling must not cause data
    loss). An orphaned backend is harmless and is reused on the next launch.
    """
    now = time.monotonic()
    with _LOCK:
        expired = [k for k, ts in _CLIENTS.items() if now - ts > stale_sec]
        for k in expired:
            del _CLIENTS[k]
        if _CLIENTS:
            return False
        if _RESUME_PENDING_UNTIL > 0:
            # Give a newly launched browser a bounded window to ping. If it
            # never appears, clean up instead of leaking an orphan forever.
            return now >= _RESUME_PENDING_UNTIL
        # No explicit goodbye means crash/sleep/hang: keep the process alive.
        return _LAST_BYE_TS > 0 and (now - _LAST_BYE_TS) >= grace_sec


def _cache_put_parsed(bid: str, parsed: dict):
    _PARSED_CACHE[bid] = parsed
    _PARSED_CACHE.move_to_end(bid)
    while len(_PARSED_CACHE) > _PARSED_CACHE_MAX:
        _PARSED_CACHE.popitem(last=False)

DEFAULT_SETTINGS = {
    'theme': 'warm-ink',  # 'warm-ink' | 'mint-sage'
    'fontFamily': 'serif',  # 'serif' | 'kai' | 'sans'
    'fontSize': 19,
    'lineHeight': 1.9,
    'contentWidth': 740,
    'aiBaseUrl': 'https://api.openai.com/v1',
    'aiApiKey': '',
    'aiModel': 'gpt-4o-mini',
    'aiSystemPrompt': '你是一位温和、博学、敏锐的共读伙伴。请紧扣用户引用的原文段落进行解释、延伸或讨论，语言自然简洁，避免空洞套话。',
    'ttsVoice': 'zh-CN-XiaoxiaoNeural',
    'ttsRate': '+0%',
    'seenWhatsNewVersion': '',
}

TTS_VOICES = [
    {'id': 'zh-CN-XiaoxiaoNeural', 'label': '晓晓（女声·温柔自然）'},
    {'id': 'zh-CN-YunxiNeural', 'label': '云希（男声·清朗叙事）'},
    {'id': 'zh-CN-YunjianNeural', 'label': '云健（男声·沉稳厚重）'},
    {'id': 'zh-CN-XiaoyiNeural', 'label': '晓伊（女声·轻快亲切）'},
    {'id': 'en-US-AriaNeural', 'label': 'Aria（英文·自然女声）'},
    {'id': 'en-US-GuyNeural', 'label': 'Guy（英文·沉稳男声）'},
]


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    _atomic_write_json(path, data, keep_backup=False)


def _get_library():
    return _load_json(LIBRARY_FILE, {'books': []})


def _get_highlights():
    return _load_json(HIGHLIGHTS_FILE, {'items': []})


def _save_highlights(data: dict, max_snapshots: int = 10):
    """Save highlights.json atomically with rolling snapshots and a >50% drop fuse."""
    if os.path.isfile(HIGHLIGHTS_FILE):
        try:
            with open(HIGHLIGHTS_FILE, 'rb') as f:
                prev_bytes = f.read()
            prev_obj = json.loads(prev_bytes.decode('utf-8'))
            old_n = len(prev_obj.get('items') or []) if isinstance(prev_obj, dict) else 0
            new_n = len(data.get('items') or []) if isinstance(data, dict) else 0
            os.makedirs(BACKUPS_DIR, exist_ok=True)
            stamp = time.strftime('%Y%m%d-%H%M%S')
            uniq = uuid.uuid4().hex[:6]
            snap = os.path.join(BACKUPS_DIR, f'highlights_{stamp}_{uniq}.json')
            _atomic_write_bytes(snap, prev_bytes)
            rolling = sorted(
                fn for fn in os.listdir(BACKUPS_DIR)
                if fn.startswith('highlights_') and not fn.startswith('highlights_fuse_') and fn.endswith('.json')
            )
            while len(rolling) > max_snapshots:
                oldest = rolling.pop(0)
                try:
                    os.remove(os.path.join(BACKUPS_DIR, oldest))
                except OSError:
                    pass
            if old_n >= 4 and new_n <= old_n * 0.5:
                fuse = os.path.join(BACKUPS_DIR, f'highlights_fuse_{stamp}_{old_n}to{new_n}_{uniq}.json')
                _atomic_write_bytes(fuse, prev_bytes)
        except Exception:
            pass
    _atomic_write_json(HIGHLIGHTS_FILE, data, keep_backup=False)


def _default_secrets_file() -> str:
    override = os.environ.get('AURA_SECRETS_FILE')
    if override:
        return os.path.abspath(override)
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
        return os.path.join(base, 'AuraReader', 'secrets.json')
    return os.path.join(os.path.expanduser('~'), '.config', 'aura-reader', 'secrets.json')


SECRETS_FILE = _default_secrets_file()


def _mask_api_key(key: str) -> str:
    k = (key or '').strip()
    if not k:
        return ''
    if len(k) <= 8:
        return '****'
    return f'{k[:4]}…{k[-4:]}'


def _save_secrets(data: dict):
    os.makedirs(os.path.dirname(SECRETS_FILE), exist_ok=True)
    _save_json(SECRETS_FILE, data)
    try:
        os.chmod(SECRETS_FILE, 0o600)
    except OSError:
        pass


def _get_api_key() -> str:
    sec = _load_json(SECRETS_FILE, {})
    key = (sec.get('aiApiKey') or '').strip()
    if key:
        return key
    # Seamless one-time migration from legacy settings.json inside DATA_DIR
    raw_cfg = _load_json(SETTINGS_FILE, {})
    legacy = (raw_cfg.get('aiApiKey') or '').strip()
    if legacy:
        _save_secrets({'aiApiKey': legacy})
        raw_cfg.pop('aiApiKey', None)
        _save_json(SETTINGS_FILE, raw_cfg)
        return legacy
    return ''


def _set_api_key(key: str):
    k = (key or '').strip()
    if k:
        _save_secrets({'aiApiKey': k})
    else:
        _save_secrets({})


def _get_settings():
    s = dict(DEFAULT_SETTINGS)
    raw = _load_json(SETTINGS_FILE, {})
    # Never leak legacy plaintext aiApiKey from settings.json back to settings dict
    raw_legacy = raw.pop('aiApiKey', None)
    if raw_legacy and not (_load_json(SECRETS_FILE, {}).get('aiApiKey') or '').strip():
        _save_secrets({'aiApiKey': str(raw_legacy).strip()})
        _save_json(SETTINGS_FILE, raw)
    s.update(raw)
    s['aiApiKey'] = _get_api_key()
    return s


def _get_public_settings():
    s = _get_settings()
    api_key = s.pop('aiApiKey', '') or ''
    s['hasApiKey'] = bool(api_key.strip())
    s['aiApiKeyMask'] = _mask_api_key(api_key)
    return s


def _find_book_meta(bid: str):
    with _LOCK:
        if bid in _TEMP_BOOKS:
            return _TEMP_BOOKS[bid]
    lib = _get_library().get('books', [])
    return next((b for b in lib if b['id'] == bid), None)


def _book_file_path(book_meta) -> str:
    if book_meta.get('temporary') and book_meta.get('sourcePath'):
        return book_meta['sourcePath']
    return os.path.join(BOOKS_DIR, book_meta['filename'])


def _get_parsed(book_meta):
    bid = book_meta['id']
    if bid in _PARSED_CACHE:
        _PARSED_CACHE.move_to_end(bid)
        return _PARSED_CACHE[bid]
    fp = _book_file_path(book_meta)
    covers_target = os.path.join(PDF_CACHE_DIR, bid) if book_meta.get('temporary') else COVERS_DIR
    parsed = parse_book(fp, bid, covers_target, default_title=book_meta.get('title', ''))
    _cache_put_parsed(bid, parsed)
    return parsed


def _ensure_chapter_loaded(book_meta, book, cidx: int):
    ch = book['chapters'][cidx]
    if ch.get('lazy') and book_meta.get('format') == 'PDF':
        fp = _book_file_path(book_meta)
        loaded = parse_pdf_chapter(fp, book_meta['id'], ch, body_size=book.get('bodySize', 11.0))
        book['chapters'][cidx] = loaded
        return loaded
    return ch


def _normalize_chat_url(base_url: str) -> str:
    u = (base_url or '').strip().rstrip('/')
    if not u:
        raise ValueError('请先填写 AI Base URL')
    if u.endswith('/chat/completions'):
        return u
    if re.search(r'/v\d+$', u):
        return u + '/chat/completions'
    return u + '/v1/chat/completions'


def _ink_hex_to_hl_color(hex_val) -> str:
    h = str(hex_val or '').lower()
    if h == '#e0455a':
        return 'red'
    if h in ('#f2b00c', '#d89b14'):
        return 'amber'
    return 'blue'


def _collect_pdf_free_texts(lib: dict, book_id=None) -> dict:
    """Return {book_id: [(pno, y, text, color, tid), ...]} sorted by (pno, y)."""
    out = {}
    target_bids = [book_id] if book_id else list(lib.keys())
    for bid in target_bids:
        b = lib.get(bid)
        if not b or b.get('format') != 'PDF':
            continue
        pages = _get_pdf_ink(bid).get('pages', {})
        notes = []
        for p_key, pdata in pages.items():
            try:
                pno = int(p_key)
            except (TypeError, ValueError):
                continue
            for tb in (pdata.get('texts') or []):
                txt = (tb.get('text') or '').strip()
                if txt:
                    notes.append((pno, float(tb.get('y', 0) or 0), txt, _ink_hex_to_hl_color(tb.get('color')), tb.get('id') or ''))
        if notes:
            notes.sort(key=lambda x: (x[0], x[1]))
            out[bid] = notes
    return out


def _export_markdown(book_id=None) -> str:
    lib = {b['id']: b for b in _get_library().get('books', [])}
    items = _get_highlights().get('items', [])
    if book_id:
        items = [x for x in items if x.get('bookId') == book_id]

    by_book = {}
    for it in items:
        by_book.setdefault(it['bookId'], []).append(it)

    pdf_texts_by_book = _collect_pdf_free_texts(lib, book_id)
    for bid in pdf_texts_by_book:
        by_book.setdefault(bid, [])

    if not by_book:
        return '# 划线与批注\n\n（暂无记录）\n'

    color_labels = {
        'blue': '重点',
        'red': '摘录',
        'amber': '疑问',
        'coral': '摘录',
        'sage': '论点',
    }

    lines = ['# 阅读划线与批注', '']
    for bid, group in by_book.items():
        b = lib.get(bid, {})
        btitle = b.get('title', '未知书籍')
        bauthor = b.get('author', '')
        lines.append(f'## 《{btitle}》' + (f' · {bauthor}' if bauthor else ''))
        lines.append('')
        group.sort(key=lambda x: (x.get('chapterIdx', 0), x.get('paraIdx', 0), x.get('createdAt', 0)))
        last_ch = None
        for it in group:
            ch = it.get('chapterTitle') or f"第 {it.get('chapterIdx', 0) + 1} 节"
            if ch != last_ch:
                lines.append(f'### {ch}')
                lines.append('')
                last_ch = ch
            lbl = color_labels.get(it.get('color', 'amber'), '重点')
            quote = (it.get('quote') or '').strip()
            note = (it.get('note') or '').strip()
            # Multi-paragraph highlights carry newlines; keep every line in the blockquote.
            quote_md = quote.replace('\r\n', '\n').replace('\n', '\n> ')
            lines.append(f'> **[{lbl}]** {quote_md}')
            if note:
                lines.append(f'>\n> *批注*：{note}')
            lines.append('')
        ft_notes = pdf_texts_by_book.get(bid)
        if ft_notes:
            lines.append('### PDF 原版页 · 页边自由批注')
            lines.append('')
            for pno, _, txt, _, _ in ft_notes:
                txt_md = txt.replace('\r\n', '\n').replace('\n', '\n> ')
                lines.append(f'> **[第 {pno + 1} 页 · 页边批注]** {txt_md}')
                lines.append('')
    return '\n'.join(lines)


async def _synthesize_tts(text: str, voice: str, rate: str, out_path: str):
    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await comm.save(out_path)


def _render_pdf_page(book_meta, page_idx: int, scale: float = 1.6) -> str:
    import pymupdf

    bid = book_meta['id']
    scale = max(0.8, min(3.0, float(scale)))
    scale_tag = int(round(scale * 100))
    book_cache = os.path.join(PDF_CACHE_DIR, bid)
    os.makedirs(book_cache, exist_ok=True)
    out_path = os.path.join(book_cache, f'p{page_idx}_s{scale_tag}.jpg')
    if os.path.isfile(out_path):
        return out_path

    fp = _book_file_path(book_meta)
    with pymupdf.open(fp) as doc:
        if page_idx < 0 or page_idx >= len(doc):
            raise IndexError('页码超出范围')
        pix = doc[page_idx].get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        tmp_path = out_path + f'.{uuid.uuid4().hex[:6]}.tmp'
        pix.save(tmp_path, output='jpeg', jpg_quality=85)
        os.replace(tmp_path, out_path)
    return out_path


def _pick_folder_dialog(initial_dir: str) -> str:
    tmp_out = os.path.join(DATA_DIR, f'_pick_{uuid.uuid4().hex[:8]}.txt')
    init_d = initial_dir if os.path.isdir(initial_dir) else ROOT
    try:
        if os.name == 'nt':
            ps_script = r'''
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class AuraPickNative {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
}
"@
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '选择灵光阅读数据目录'
$d.UseDescriptionForTitle = $true
$d.ShowNewFolderButton = $true
$d.SelectedPath = $env:AURA_PICK_INIT

# A visible topmost owner is essential. A never-shown Form does not always
# propagate TopMost to the native folder dialog, so Edge can cover it.
$owner = New-Object System.Windows.Forms.Form
$owner.Text = '灵光阅读 · 选择数据目录'
$owner.FormBorderStyle = 'None'
$owner.StartPosition = 'CenterScreen'
$owner.ShowInTaskbar = $true
$owner.TopMost = $true
$owner.Width = 1
$owner.Height = 1
$owner.Opacity = 0.01
$owner.Show()
$owner.Activate()
[void][AuraPickNative]::BringWindowToTop($owner.Handle)
[void][AuraPickNative]::SetForegroundWindow($owner.Handle)
[System.Windows.Forms.Application]::DoEvents()

$res = if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $d.SelectedPath } else { '' }
$owner.Close()
$owner.Dispose()
[System.IO.File]::WriteAllText($env:AURA_PICK_OUT, $res, [System.Text.UTF8Encoding]::new($false))
'''
            env = dict(os.environ, AURA_PICK_INIT=init_d, AURA_PICK_OUT=tmp_out)
            flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            subprocess.run(
                ['powershell', '-NoProfile', '-STA', '-WindowStyle', 'Hidden', '-Command', ps_script],
                env=env, creationflags=flags, timeout=180,
            )
        else:
            code = (
                "import sys, tkinter as tk; from tkinter import filedialog; "
                "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
                "p = filedialog.askdirectory(initialdir=sys.argv[1], title='选择灵光阅读数据目录'); "
                "r.destroy(); "
                "open(sys.argv[2], 'w', encoding='utf-8').write(p or '')"
            )
            subprocess.run([sys.executable, '-c', code, init_d, tmp_out], timeout=180)
        if os.path.isfile(tmp_out):
            with open(tmp_out, 'r', encoding='utf-8') as f:
                return f.read().strip()
        return ''
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


def _switch_data_dir(new_dir: str, migrate: bool = True, cleanup_old: bool = False):
    new_dir = os.path.abspath((new_dir or '').strip().strip('"'))
    if not new_dir or not os.path.isabs(new_dir):
        raise ValueError('请输入有效的绝对路径（例如 E:\\AuraReaderData）')
    old_dir = os.path.abspath(DATA_DIR)
    if os.path.normcase(new_dir) == os.path.normcase(old_dir):
        return old_dir
    if os.path.normcase(new_dir) == os.path.normcase(os.path.abspath(ROOT)):
        raise ValueError('不能直接选择软件程序根目录，请在其下或其它盘新建专用文件夹')
    try:
        common = os.path.commonpath([os.path.normcase(old_dir), os.path.normcase(new_dir)])
        if common == os.path.normcase(old_dir):
            raise ValueError('新目录不能位于当前数据目录内部')
        if common == os.path.normcase(new_dir):
            raise ValueError('新目录不能是当前数据目录的上级目录')
    except ValueError as e:
        if '目录' in str(e):
            raise

    with _LOCK:
        for sub in ('', 'books', 'covers', 'tts_cache', 'pdf_cache', 'pdf_ink', 'backups'):
            os.makedirs(os.path.join(new_dir, sub) if sub else new_dir, exist_ok=True)

        if migrate:
            for fname in ('library.json', 'highlights.json', 'settings.json'):
                src_f = os.path.join(old_dir, fname)
                if os.path.isfile(src_f):
                    shutil.copy2(src_f, os.path.join(new_dir, fname))
            for sub in ('books', 'covers', 'pdf_ink', 'backups'):
                src_sub = os.path.join(old_dir, sub)
                dst_sub = os.path.join(new_dir, sub)
                if os.path.isdir(src_sub):
                    for item in os.listdir(src_sub):
                        sp = os.path.join(src_sub, item)
                        dp = os.path.join(dst_sub, item)
                        if os.path.isfile(sp):
                            shutil.copy2(sp, dp)
                        elif os.path.isdir(sp):
                            # pdf_ink now stores per-book directories.
                            shutil.copytree(sp, dp, dirs_exist_ok=True)

        _save_json(STORAGE_CONFIG_FILE, {'dataDir': new_dir})
        _record_data_location(new_dir)
        _apply_data_dir(new_dir)
        _PARSED_CACHE.clear()

        if migrate and cleanup_old:
            for fname in ('library.json', 'highlights.json', 'settings.json'):
                old_f = os.path.join(old_dir, fname)
                if os.path.isfile(old_f):
                    try:
                        os.remove(old_f)
                    except Exception:
                        pass
            for sub in ('books', 'covers', 'tts_cache', 'pdf_cache', 'pdf_ink', 'backups'):
                old_sub = os.path.join(old_dir, sub)
                if os.path.isdir(old_sub):
                    shutil.rmtree(old_sub, ignore_errors=True)
    return DATA_DIR


def _dir_size_bytes(path: str) -> int:
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _clear_caches() -> int:
    with _LOCK:
        freed = _dir_size_bytes(PDF_CACHE_DIR) + _dir_size_bytes(TTS_CACHE_DIR)
        for d in (PDF_CACHE_DIR, TTS_CACHE_DIR):
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d, exist_ok=True)
    return freed


class InkConflictError(Exception):
    def __init__(self, current_rev: int, current_page=None):
        super().__init__('批注页面已在另一个窗口更新')
        self.current_rev = current_rev
        self.current_page = current_page or {'strokes': [], 'texts': []}


def _ink_book_dir(bid: str) -> str:
    return os.path.join(PDF_INK_DIR, bid)


def _ink_page_path(bid: str, pno: int) -> str:
    return os.path.join(_ink_book_dir(bid), f'p{int(pno):06d}.json')


def _fsync_dir(path: str):
    """Best-effort directory fsync; Windows does not support opening dirs."""
    if os.name == 'nt':
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_bytes(path: str, data: bytes):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp = f'{path}.{uuid.uuid4().hex[:10]}.tmp'
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(parent)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _atomic_write_json(path: str, data: dict, keep_backup: bool = False):
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    if keep_backup and os.path.isfile(path):
        # Write the backup first. If this fails, the primary is untouched.
        with open(path, 'rb') as f:
            previous = f.read()
        _atomic_write_bytes(path + '.bak', previous)
    _atomic_write_bytes(path, payload)


def _normalize_ink_page(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError('批注页数据必须是对象')
    strokes_raw = raw.get('strokes', [])
    texts_raw = raw.get('texts', [])
    if not isinstance(strokes_raw, list) or not isinstance(texts_raw, list):
        raise ValueError('strokes 与 texts 必须是数组')
    strokes = []
    for item in strokes_raw:
        if not isinstance(item, dict):
            continue
        st = json.loads(json.dumps(item, ensure_ascii=False))
        if not st.get('id'):
            canonical = json.dumps(st, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
            st['id'] = 's' + hashlib.sha1(canonical.encode('utf-8')).hexdigest()[:16]
        strokes.append(st)
    texts = []
    for item in texts_raw:
        if not isinstance(item, dict):
            continue
        tb = json.loads(json.dumps(item, ensure_ascii=False))
        if not tb.get('id'):
            canonical = json.dumps(tb, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
            tb['id'] = 't' + hashlib.sha1(canonical.encode('utf-8')).hexdigest()[:16]
        texts.append(tb)
    return {'strokes': strokes, 'texts': texts}


def _decode_ink_page(raw_bytes: bytes) -> dict:
    obj = json.loads(raw_bytes.decode('utf-8'))
    page = _normalize_ink_page(obj)
    page['rev'] = max(0, int(obj.get('rev', 0)))
    page['updatedAt'] = int(obj.get('updatedAt', 0) or 0)
    return page


def _read_ink_page(bid: str, pno: int):
    """Read one page; transparently recover from .bak if the primary is hurt."""
    fp = _ink_page_path(bid, pno)
    if not os.path.isfile(fp):
        return None
    try:
        with open(fp, 'rb') as f:
            return _decode_ink_page(f.read())
    except Exception:
        bak = fp + '.bak'
        if not os.path.isfile(bak):
            raise
        with open(bak, 'rb') as f:
            recovered = _decode_ink_page(f.read())
        # Restore the validated backup as primary before accepting new writes.
        with open(bak, 'rb') as f:
            _atomic_write_bytes(fp, f.read())
        return recovered


def _migrate_legacy_ink(bid: str):
    """One-time lossless migration from v1.0.2 monolith to per-page files."""
    legacy = os.path.join(PDF_INK_DIR, f'{bid}.json')
    if not os.path.isfile(legacy):
        return
    with open(legacy, 'rb') as f:
        raw_bytes = f.read()
    obj = json.loads(raw_bytes.decode('utf-8'))
    pages = obj.get('pages', {})
    if not isinstance(pages, dict):
        raise ValueError('旧批注文件 pages 字段损坏')
    os.makedirs(_ink_book_dir(bid), exist_ok=True)
    stamp = int(os.path.getmtime(legacy) * 1000)
    for key, pdata in pages.items():
        try:
            pno = int(key)
        except (TypeError, ValueError):
            continue
        if pno < 0:
            continue
        dest = _ink_page_path(bid, pno)
        if os.path.isfile(dest):
            continue
        page = _normalize_ink_page(pdata)
        page['rev'] = 1
        page['updatedAt'] = stamp
        _atomic_write_json(dest, page, keep_backup=False)
    # Keep the original monolith under a clearly named backup, never delete it.
    backup = os.path.join(PDF_INK_DIR, f'{bid}.legacy-v1.bak')
    if os.path.exists(backup):
        backup += '.' + uuid.uuid4().hex[:8]
    os.replace(legacy, backup)


def _get_pdf_ink(bid: str) -> dict:
    with _LOCK:
        _migrate_legacy_ink(bid)
        pages = {}
        revs = {}
        book_dir = _ink_book_dir(bid)
        if os.path.isdir(book_dir):
            for name in sorted(os.listdir(book_dir)):
                m = re.match(r'^p(\d+)\.json$', name)
                if not m:
                    continue
                pno = int(m.group(1))
                try:
                    page = _read_ink_page(bid, pno)
                except Exception:
                    continue
                if page is None:
                    continue
                key = str(pno)
                pages[key] = {'strokes': page['strokes'], 'texts': page['texts']}
                revs[key] = page['rev']
        return {'pages': pages, '_revs': revs}


def _save_pdf_ink_page(bid: str, pno: int, raw_page: dict, base_rev: int) -> dict:
    if pno < 0 or pno > 1_000_000:
        raise ValueError('无效页码')
    with _LOCK:
        _migrate_legacy_ink(bid)
        current = _read_ink_page(bid, pno)
        current_rev = int(current['rev']) if current else 0
        if int(base_rev) != current_rev:
            raise InkConflictError(current_rev, current)
        page = _normalize_ink_page(raw_page)
        page['rev'] = current_rev + 1
        page['updatedAt'] = int(time.time() * 1000)
        _atomic_write_json(_ink_page_path(bid, pno), page, keep_backup=True)
        return page


def _delete_pdf_ink_text(bid: str, pno: int, tid: str) -> dict:
    if pno < 0 or pno > 1_000_000:
        raise ValueError('无效页码')
    with _LOCK:
        _migrate_legacy_ink(bid)
        current = _read_ink_page(bid, pno)
        if not current:
            return {'ok': False, 'deleted': False}
        texts_in = current.get('texts') or []
        texts_out = [t for t in texts_in if t.get('id') != tid]
        if len(texts_out) == len(texts_in):
            return {'ok': False, 'deleted': False}
        page = _normalize_ink_page({'strokes': current.get('strokes') or [], 'texts': texts_out})
        page['rev'] = int(current.get('rev') or 0) + 1
        page['updatedAt'] = int(time.time() * 1000)
        _atomic_write_json(_ink_page_path(bid, pno), page, keep_backup=True)
        return {'ok': True, 'deleted': True, 'rev': page['rev']}


def _save_pdf_ink(bid: str, data: dict):
    """Legacy whole-book endpoint kept for compatibility/tests.

    New clients save one page at a time through _save_pdf_ink_page().
    """
    pages = data.get('pages', {})
    if not isinstance(pages, dict):
        raise ValueError('pages 必须是对象')
    revs = {}
    with _LOCK:
        _migrate_legacy_ink(bid)
        for key, raw_page in pages.items():
            pno = int(key)
            current = _read_ink_page(bid, pno)
            page = _normalize_ink_page(raw_page)
            page['rev'] = (int(current['rev']) if current else 0) + 1
            page['updatedAt'] = int(time.time() * 1000)
            _atomic_write_json(_ink_page_path(bid, pno), page, keep_backup=True)
            revs[str(pno)] = page['rev']
    return revs


def _hex_to_rgb_norm(hex_str: str):
    h = (hex_str or '#388be3').lstrip('#')
    if len(h) != 6:
        return (0.22, 0.55, 0.89)
    try:
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except ValueError:
        return (0.22, 0.55, 0.89)


def _export_annotated_pdf_bytes(book_meta) -> bytes:
    import pymupdf

    fp = os.path.join(BOOKS_DIR, book_meta['filename'])
    ink = _get_pdf_ink(book_meta['id']).get('pages', {})
    with pymupdf.open(fp) as doc:
        orig_page_count = len(doc)
        overflow_notes = []
        base_w, base_h = 595.0, 842.0
        sorted_pages = []
        for p_key, pdata in ink.items():
            try:
                pno = int(p_key)
            except ValueError:
                continue
            if 0 <= pno < orig_page_count and isinstance(pdata, dict):
                sorted_pages.append((pno, pdata))
        sorted_pages.sort(key=lambda item: item[0])

        for pno, pdata in sorted_pages:
            page = doc[pno]
            pw, ph = page.rect.width, page.rect.height
            base_w, base_h = max(base_w, pw), max(base_h, ph)

            # Burn freehand strokes as crisp vector paths
            for st in pdata.get('strokes', []):
                pts = st.get('points') or []
                if len(pts) < 2:
                    continue
                color = _hex_to_rgb_norm(st.get('color', '#388be3'))
                width = max(0.8, min(14.0, float(st.get('width', 0.0032)) * pw))
                shape = page.new_shape()
                abs_pts = [pymupdf.Point(float(pt[0]) * pw, float(pt[1]) * ph) for pt in pts]
                shape.draw_polyline(abs_pts)
                shape.finish(color=color, width=width, lineCap=1, lineJoin=1)
                shape.commit()

            # Burn free-floating text notes (expand from anchor & shrink-to-fit; spill to appendix if still too long)
            for tb in pdata.get('texts', []):
                txt = (tb.get('text') or '').strip()
                if not txt:
                    continue
                x = max(0.0, min(0.95, float(tb.get('x', 0.1)))) * pw
                y = max(0.0, min(0.95, float(tb.get('y', 0.1)))) * ph
                color = _hex_to_rgb_norm(tb.get('color', '#e0455a'))
                fs = max(8.0, min(28.0, float(tb.get('size', 0.02)) * pw))
                has_cjk = any(ord(ch) > 127 for ch in txt)
                fname = 'china-s' if has_cjk else 'helv'

                custom_w = float(tb.get('w') or 0)
                pref_w = max(80.0, min(pw - x - 8, custom_w * pw)) if custom_w > 0.05 else max(180.0, pw * 0.42)
                candidates = [
                    (pymupdf.Rect(x, y, min(pw - 8, x + pref_w), min(ph - 8, y + ph * 0.35)), fs),
                    (pymupdf.Rect(x, y, max(x + 40, pw - 12), max(y + 20, ph - 12)), fs),
                ]
                for scale in (0.85, 0.72, 0.6):
                    nfs = max(7.0, round(fs * scale, 1))
                    candidates.append((pymupdf.Rect(x, y, max(x + 40, pw - 12), max(y + 20, ph - 12)), nfs))

                placed = False
                for rect, try_fs in candidates:
                    if rect.width < 24 or rect.height < 12:
                        continue
                    try:
                        rc = page.insert_textbox(rect, txt, fontsize=try_fs, fontname=fname, color=color)
                        if rc >= 0:
                            placed = True
                            break
                    except Exception:
                        continue

                if not placed:
                    # Keep a pointer at the original anchor and spill full text onto a clean appendix page
                    marker = '[批注过长，全文见文末]'
                    try:
                        page.insert_text(
                            pymupdf.Point(min(x, max(12, pw - 130)), max(14, min(y + 10, ph - 12))),
                            marker, fontsize=8.0, fontname='china-s', color=color,
                        )
                    except Exception:
                        pass
                    overflow_notes.append((pno + 1, txt, color))

        if overflow_notes:
            app_w, app_h = max(420.0, base_w), max(595.0, base_h)
            margin = 36.0
            for src_pno, full_txt, color in overflow_notes:
                remaining = f'【第 {src_pno} 页 · 完整批注】\n{full_txt}'
                while remaining:
                    apage = doc.new_page(width=app_w, height=app_h)
                    arect = pymupdf.Rect(margin, margin, app_w - margin, app_h - margin)
                    rc = apage.insert_textbox(arect, remaining, fontsize=10.5, fontname='china-s', color=color)
                    if rc >= 0:
                        break
                    # Chunk long text safely across multiple appendix pages
                    lo, hi = 1, len(remaining)
                    best = 1
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        test_p = doc.new_page(width=app_w, height=app_h)
                        trc = test_p.insert_textbox(arect, remaining[:mid], fontsize=10.5, fontname='china-s', color=color)
                        doc.delete_page(len(doc) - 1)
                        if trc >= 0:
                            best = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    apage.insert_textbox(arect, remaining[:best], fontsize=10.5, fontname='china-s', color=color)
                    remaining = remaining[best:].lstrip()

        return doc.tobytes(garbage=2, deflate=True)


def _parse_ver_tuple(v: str):
    nums = re.findall(r'\d+', str(v or ''))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def _check_github_update():
    url = f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest'
    req = urllib.request.Request(
        url,
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'AuraReader/' + APP_VERSION},
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        latest_tag = (data.get('tag_name') or '').strip()
        html_url = data.get('html_url') or f'https://github.com/{GITHUB_REPO}/releases'
        notes = (data.get('body') or '').strip()[:260]
        has_update = _parse_ver_tuple(latest_tag) > _parse_ver_tuple(APP_VERSION)
        return {
            'current': 'v' + APP_VERSION,
            'latest': latest_tag or ('v' + APP_VERSION),
            'hasUpdate': has_update,
            'url': html_url,
            'notes': notes,
        }
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {
                'current': 'v' + APP_VERSION,
                'latest': 'v' + APP_VERSION,
                'hasUpdate': False,
                'url': f'https://github.com/{GITHUB_REPO}/releases',
                'notes': '仓库尚未发布更新的 Release',
            }
        raise RuntimeError(f'GitHub 返回 HTTP {e.code}')
    except Exception as e:
        raise RuntimeError(f'无法连接 GitHub（{e}）')


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(262144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _import_book_file(src_path: str, original_name: str, content_hash: str = ''):
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in ('.epub', '.txt', '.md', '.markdown', '.pdf'):
        raise ValueError(f'暂不支持的文件格式：{ext}（当前支持 EPUB / TXT / MD / PDF）')

    bid = uuid.uuid4().hex[:12]
    dest_name = f'{bid}{ext}'
    dest_path = os.path.join(BOOKS_DIR, dest_name)
    shutil.copy2(src_path, dest_path)

    try:
        orig_stem = os.path.splitext(original_name)[0].strip()
        parsed = parse_book(dest_path, bid, COVERS_DIR, default_title=orig_stem)
    except Exception:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise

    meta = {
        'id': bid,
        'title': parsed['title'] or os.path.splitext(original_name)[0],
        'author': parsed['author'] or '未知作者',
        'format': parsed['format'],
        'filename': dest_name,
        'cover': parsed['cover'],
        'chapterCount': len(parsed['chapters']),
        'totalChars': sum(c['charCount'] for c in parsed['chapters']),
        'status': 'unread',
        'tags': [],
        'progress': {'chapterIdx': 0, 'paraIdx': 0, 'scrollTop': 0, 'percent': 0},
        'addedAt': int(time.time() * 1000),
        'lastReadAt': int(time.time() * 1000),
        'contentHash': content_hash or _file_sha256(dest_path),
    }
    if parsed.get('pageCount'):
        meta['pageCount'] = parsed['pageCount']
    _cache_put_parsed(bid, parsed)
    with _LOCK:
        lib = _get_library()
        lib['books'].insert(0, meta)
        _save_json(LIBRARY_FILE, lib)
    return meta


def _open_temp_book(src_path: str) -> dict:
    """Open a local file for read-only preview without copying it into data/books."""
    src = os.path.abspath((src_path or '').strip().strip('"'))
    if not src or not os.path.isfile(src):
        raise ValueError('文件不存在')
    ext = os.path.splitext(src)[1].lower()
    if ext not in ('.epub', '.txt', '.md', '.markdown', '.pdf'):
        raise ValueError(f'暂不支持的文件格式：{ext}')

    with _LOCK:
        for tid, existing in _TEMP_BOOKS.items():
            if existing.get('sourcePath') == src:
                _TEMP_BOOKS.move_to_end(tid)
                return {'book': existing, 'temporary': True}

    tid = 'tmp_' + uuid.uuid4().hex[:10]
    orig_stem = os.path.splitext(os.path.basename(src))[0].strip()
    covers_tmp = os.path.join(PDF_CACHE_DIR, tid)
    parsed = parse_book(src, tid, covers_tmp, default_title=orig_stem)
    meta = {
        'id': tid,
        'title': parsed['title'] or orig_stem,
        'author': parsed['author'] or '未知作者',
        'format': parsed['format'],
        'filename': os.path.basename(src),
        'sourcePath': src,
        'temporary': True,
        'cover': None,
        'chapterCount': len(parsed['chapters']),
        'totalChars': sum(c['charCount'] for c in parsed['chapters']),
        'status': 'unread',
        'tags': [],
        'progress': {'chapterIdx': 0, 'paraIdx': 0, 'scrollTop': 0, 'percent': 0},
    }
    if parsed.get('pageCount'):
        meta['pageCount'] = parsed['pageCount']
    with _LOCK:
        _TEMP_BOOKS[tid] = meta
        _TEMP_BOOKS.move_to_end(tid)
        while len(_TEMP_BOOKS) > _TEMP_BOOKS_MAX:
            old_id, _ = _TEMP_BOOKS.popitem(last=False)
            _PARSED_CACHE.pop(old_id, None)
            cleanup_temp_cache(old_id)
    _cache_put_parsed(tid, parsed)
    return {'book': meta, 'temporary': True}


def _promote_temp_book(tid: str) -> dict:
    with _LOCK:
        tmeta = _TEMP_BOOKS.get(tid)
    if not tmeta:
        raise ValueError('临时预览书籍不存在或已失效')
    src = tmeta.get('sourcePath') or ''
    res = _import_or_find_local_file(src)
    with _LOCK:
        _TEMP_BOOKS.pop(tid, None)
        _PARSED_CACHE.pop(tid, None)
        cleanup_temp_cache(tid)
    return res


def _import_or_find_local_file(src_path: str) -> dict:
    src = os.path.abspath((src_path or '').strip().strip('"'))
    if not src or not os.path.isfile(src):
        raise ValueError('文件不存在')
    ext = os.path.splitext(src)[1].lower()
    if ext not in ('.epub', '.txt', '.md', '.markdown', '.pdf'):
        raise ValueError(f'暂不支持的文件格式：{ext}')

    file_hash = _file_sha256(src)
    src_size = os.path.getsize(src)
    with _LOCK:
        lib = _get_library()
        changed = False
        for meta in lib.get('books', []):
            if meta.get('contentHash') == file_hash:
                return {'book': meta, 'deduped': True}
            if not meta.get('contentHash'):
                existing_fp = os.path.join(BOOKS_DIR, meta.get('filename', ''))
                if os.path.isfile(existing_fp) and os.path.getsize(existing_fp) == src_size:
                    try:
                        eh = _file_sha256(existing_fp)
                        meta['contentHash'] = eh
                        changed = True
                        if eh == file_hash:
                            _save_json(LIBRARY_FILE, lib)
                            return {'book': meta, 'deduped': True}
                    except Exception:
                        pass
        if changed:
            _save_json(LIBRARY_FILE, lib)

    meta = _import_book_file(src, os.path.basename(src), content_hash=file_hash)
    return {'book': meta, 'deduped': False}


class ReaderHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep console quiet

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text, content_type='text/plain; charset=utf-8', status=200, filename=None):
        body = text.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        if filename:
            encoded = urllib.parse.quote(filename)
            self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{encoded}")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, fp, cache_seconds=0):
        if not os.path.isfile(fp):
            self._send_json({'error': 'File not found'}, 404)
            return
        ctype, _ = mimetypes.guess_type(fp)
        ctype = ctype or 'application/octet-stream'
        if ctype.startswith('text/') and 'charset=' not in ctype:
            ctype += '; charset=utf-8'
        with open(fp, 'rb') as f:
            data = f.read()
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        if cache_seconds > 0:
            self.send_header('Cache-Control', f'public, max-age={cache_seconds}')
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        length = int(self.headers.get('Content-Length', 0))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def _send_embedded_static(self, name: str) -> bool:
        if not getattr(sys, 'frozen', False):
            return False
        try:
            import _embedded_assets
            blob = _embedded_assets.ASSETS.get(name)
            if not blob:
                return False
            data = zlib.decompress(blob)
            ctype, _ = mimetypes.guess_type(name)
            ctype = ctype or 'application/octet-stream'
            if ctype.startswith('text/') and 'charset=' not in ctype:
                ctype += '; charset=utf-8'
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True
        except Exception:
            return False

    def _check_local_origin(self) -> bool:
        allowed = {'127.0.0.1', 'localhost', '::1', '[::1]'}
        host_hdr = (self.headers.get('Host') or '').strip()
        if host_hdr:
            parsed_host = urllib.parse.urlparse('//' + host_hdr).hostname or ''
            if parsed_host.lower() not in allowed:
                self._send_json({'error': 'Forbidden host'}, 403)
                return False
        origin = (self.headers.get('Origin') or '').strip()
        if origin:
            o = urllib.parse.urlparse(origin)
            if o.scheme not in ('http', 'https') or (o.hostname or '').lower() not in allowed:
                self._send_json({'error': 'Forbidden origin'}, 403)
                return False
        sec_site = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
        if sec_site == 'cross-site':
            self._send_json({'error': 'Forbidden cross-site request'}, 403)
            return False
        return True

    def do_GET(self):
        if not self._check_local_origin():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        p = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if p in ('/', '/index.html'):
            if self._send_embedded_static('index.html'):
                return
            return self._send_file(os.path.join(STATIC_DIR, 'index.html'))
        if p.startswith('/static/'):
            rel = os.path.basename(p)
            if self._send_embedded_static(rel):
                return
            return self._send_file(os.path.join(STATIC_DIR, rel))
        if p.startswith('/covers/'):
            rel = os.path.basename(p)
            return self._send_file(os.path.join(COVERS_DIR, rel))
        if p.startswith('/tts_cache/'):
            rel = os.path.basename(p)
            return self._send_file(os.path.join(TTS_CACHE_DIR, rel))

        if p == '/api/library':
            return self._send_json({'books': _get_library().get('books', [])})

        if p == '/api/settings':
            s = _get_public_settings()
            return self._send_json({'settings': s, 'voices': TTS_VOICES})

        if p == '/api/storage':
            cache_bytes = _dir_size_bytes(PDF_CACHE_DIR) + _dir_size_bytes(TTS_CACHE_DIR)
            return self._send_json({'dataDir': DATA_DIR, 'defaultDataDir': DEFAULT_DATA_DIR, 'cacheBytes': cache_bytes, 'version': 'v' + APP_VERSION})

        if p == '/api/version/check':
            try:
                return self._send_json(_check_github_update())
            except Exception as e:
                return self._send_json({'error': str(e), 'current': 'v' + APP_VERSION}, 502)

        if p == '/api/highlights':
            book_id = qs.get('book_id', [None])[0]
            include_pdf = qs.get('include_pdf_texts', ['0'])[0] == '1'
            items = list(_get_highlights().get('items', []))
            if book_id:
                items = [x for x in items if x.get('bookId') == book_id]
            if include_pdf:
                lib = {b['id']: b for b in _get_library().get('books', [])}
                for bid, notes in _collect_pdf_free_texts(lib, book_id).items():
                    for pno, _, txt, col, tid in notes:
                        items.append({
                            'id': f'pdftext:{bid}:{pno}:{tid}',
                            'kind': 'pdf_text',
                            'bookId': bid,
                            'pageIdx': pno,
                            'textId': tid,
                            'chapterIdx': 0,
                            'chapterTitle': f'第 {pno + 1} 页 · 页边自由批注',
                            'paraIdx': -1,
                            'quote': txt,
                            'note': '',
                            'color': col,
                        })
            return self._send_json({'items': items})

        if p == '/api/highlights/export':
            book_id = qs.get('book_id', [None])[0]
            md = _export_markdown(book_id)
            return self._send_text(md, 'text/markdown; charset=utf-8', filename='reading-notes.md')

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)$', p)
        if m:
            bid = m.group(1)
            meta = _find_book_meta(bid)
            if not meta:
                return self._send_json({'error': '书籍不存在'}, 404)
            try:
                book = _get_parsed(meta)
                toc = []
                for c in book['chapters']:
                    item = {'idx': c['idx'], 'title': c['title'], 'charCount': c['charCount']}
                    if 'pageStart' in c:
                        item['pageStart'] = c['pageStart']
                        item['pageEnd'] = c['pageEnd']
                    toc.append(item)
                return self._send_json({
                    'book': meta,
                    'toc': toc,
                    'outline': book.get('outline', []),
                    'defaultViewMode': book.get('defaultViewMode', 'reflow'),
                })
            except Exception as e:
                return self._send_json({'error': str(e)}, 500)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_ink$', p)
        if m:
            bid = m.group(1)
            return self._send_json(_get_pdf_ink(bid))

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/export_annotated_pdf$', p)
        if m:
            bid = m.group(1)
            lib = _get_library().get('books', [])
            meta = next((b for b in lib if b['id'] == bid), None)
            if not meta or meta.get('format') != 'PDF':
                return self._send_json({'error': 'PDF 书籍不存在'}, 404)
            try:
                pdf_bytes = _export_annotated_pdf_bytes(meta)
                safe_name = re.sub(r'[\\/:*?"<>|]+', '_', meta.get('title') or 'annotated')[:50] + '-已批注.pdf'
                encoded = urllib.parse.quote(safe_name)
                self.send_response(200)
                self.send_header('Content-Type', 'application/pdf')
                self.send_header('Content-Length', str(len(pdf_bytes)))
                self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{encoded}")
                self.end_headers()
                self.wfile.write(pdf_bytes)
                return
            except Exception as e:
                return self._send_json({'error': f'导出批注 PDF 失败：{e}'}, 500)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/epub_res$', p)
        if m:
            bid = m.group(1)
            rel_path = posixpath.normpath((qs.get('path', [''])[0] or '').lstrip('/'))
            if not rel_path or rel_path.startswith('..') or rel_path == '.':
                return self._send_json({'error': '无效资源路径'}, 400)
            meta = _find_book_meta(bid)
            if not meta or meta.get('format') != 'EPUB':
                return self._send_json({'error': 'EPUB 书籍不存在'}, 404)
            fp = _book_file_path(meta)
            try:
                import zipfile
                with zipfile.ZipFile(fp, 'r') as zf:
                    data = zf.read(rel_path)
                ctype, _ = mimetypes.guess_type(rel_path)
                ctype = ctype or 'application/octet-stream'
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'private, max-age=86400')
                self.end_headers()
                self.wfile.write(data)
                return
            except KeyError:
                return self._send_json({'error': '图片不存在'}, 404)
            except Exception as e:
                return self._send_json({'error': f'读取插图失败：{e}'}, 500)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_page/(\d+)$', p)
        if m:
            bid, pidx = m.group(1), int(m.group(2))
            meta = _find_book_meta(bid)
            if not meta or meta.get('format') != 'PDF':
                return self._send_json({'error': 'PDF 书籍不存在'}, 404)
            try:
                scale = float(qs.get('scale', ['1.6'])[0])
            except ValueError:
                scale = 1.6
            try:
                img_path = _render_pdf_page(meta, pidx, scale=scale)
                return self._send_file(img_path, cache_seconds=86400)
            except IndexError as e:
                return self._send_json({'error': str(e)}, 404)
            except Exception as e:
                return self._send_json({'error': f'PDF 页面渲染失败：{e}'}, 500)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/search$', p)
        if m:
            bid = m.group(1)
            q = (qs.get('q', [''])[0] or '').strip()
            if not q:
                return self._send_json({'items': []})
            meta = _find_book_meta(bid)
            if not meta:
                return self._send_json({'error': '书籍不存在'}, 404)
            try:
                book = _get_parsed(meta)
                ql = q.lower()
                results = []
                pdf_doc = None
                if meta.get('format') == 'PDF':
                    import pymupdf
                    pdf_doc = pymupdf.open(_book_file_path(meta))
                try:
                    for ch_idx, ch in enumerate(book['chapters']):
                        if ch.get('lazy') and pdf_doc is not None:
                            p_st = int(ch.get('pageStart', 0))
                            p_ed = int(ch.get('pageEnd', p_st))
                            found_in_ch = False
                            for pno in range(p_st, min(len(pdf_doc), p_ed + 1)):
                                if ql in pdf_doc[pno].get_text('text').lower():
                                    found_in_ch = True
                                    break
                            if not found_in_ch:
                                continue
                            ch = _ensure_chapter_loaded(meta, book, ch_idx)
                        for para in ch.get('paras', []):
                            txt = para.get('text', '')
                            pos = txt.lower().find(ql)
                            if pos == -1:
                                continue
                            start = max(0, pos - 22)
                            end = min(len(txt), pos + len(q) + 38)
                            snippet = ('…' if start > 0 else '') + txt[start:end] + ('…' if end < len(txt) else '')
                            results.append({
                                'chapterIdx': ch['idx'],
                                'chapterTitle': ch['title'],
                                'paraIdx': para['idx'],
                                'snippet': snippet,
                            })
                            if len(results) >= 50:
                                break
                        if len(results) >= 50:
                            break
                finally:
                    if pdf_doc is not None:
                        pdf_doc.close()
                return self._send_json({'items': results})
            except Exception as e:
                return self._send_json({'error': str(e)}, 500)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/chapter/(\d+)$', p)
        if m:
            bid, cidx = m.group(1), int(m.group(2))
            meta = _find_book_meta(bid)
            if not meta:
                return self._send_json({'error': '书籍不存在'}, 404)
            try:
                book = _get_parsed(meta)
                if cidx < 0 or cidx >= len(book['chapters']):
                    return self._send_json({'error': '章节索引越界'}, 404)
                ch = _ensure_chapter_loaded(meta, book, cidx)
                return self._send_json({'chapter': ch})
            except Exception as e:
                return self._send_json({'error': str(e)}, 500)

        return self._send_json({'error': 'Not found'}, 404)

    def do_POST(self):
        if not self._check_local_origin():
            return
        parsed_url = urllib.parse.urlparse(self.path)
        p = parsed_url.path

        if p == '/api/revive':
            server_revive()
            return self._send_json({'ok': True, 'reservedSeconds': 30})

        if p == '/api/ping':
            body = self._read_json()
            client_ping(str(body.get('cid') or 'default'))
            return self._send_json({'ok': True})

        if p == '/api/bye':
            body = self._read_json()
            # If the page still has unsaved annotation data, keeping the
            # backend alive is safer than obeying a premature goodbye.
            if body.get('pending'):
                return self._send_json({'ok': True, 'deferred': True})
            client_bye(str(body.get('cid') or 'default'))
            return self._send_json({'ok': True})

        if p == '/api/books/open_path':
            try:
                body = self._read_json()
                res = _open_temp_book(str(body.get('path') or ''))
                return self._send_json(res, 200)
            except Exception as e:
                return self._send_json({'error': str(e)}, 400)

        m = re.match(r'^/api/books/(tmp_[a-zA-Z0-9_-]+)/promote$', p)
        if m:
            try:
                res = _promote_temp_book(m.group(1))
                return self._send_json(res, 200 if res.get('deduped') else 201)
            except Exception as e:
                return self._send_json({'error': str(e)}, 400)

        if p == '/api/books/upload':
            try:
                raw_name = urllib.parse.unquote(self.headers.get('X-File-Name', 'book.txt'))
                length = int(self.headers.get('Content-Length', 0))
                if length <= 0:
                    return self._send_json({'error': '文件内容为空'}, 400)
                if length > 300 * 1024 * 1024:
                    return self._send_json({'error': '文件超过 300MB 限制'}, 400)
                tmp_path = os.path.join(DATA_DIR, f'upload_{uuid.uuid4().hex[:8]}{os.path.splitext(raw_name)[1]}')
                remaining = length
                with open(tmp_path, 'wb') as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        remaining -= len(chunk)
                if remaining > 0:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                    return self._send_json({'error': '上传中断，请重试'}, 400)
                try:
                    meta = _import_book_file(tmp_path, raw_name)
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                return self._send_json({'book': meta}, 201)
            except Exception as e:
                return self._send_json({'error': str(e)}, 400)

        if p == '/api/books/import_path':
            try:
                body = self._read_json()
                fp = (body.get('path') or '').strip().strip('"')
                if not fp or not os.path.isfile(fp):
                    return self._send_json({'error': f'找不到文件：{fp}'}, 400)
                meta = _import_book_file(fp, os.path.basename(fp))
                return self._send_json({'book': meta}, 201)
            except Exception as e:
                return self._send_json({'error': str(e)}, 400)

        if p == '/api/highlights':
            body = self._read_json()
            ranges = []
            if isinstance(body.get('ranges'), list):
                for rr in body['ranges']:
                    if not isinstance(rr, dict):
                        continue
                    try:
                        r_pidx = int(rr.get('paraIdx', 0))
                        r_start = max(0, int(rr.get('startOffset', 0)))
                        r_end = int(rr.get('endOffset', r_start))
                    except (TypeError, ValueError):
                        continue
                    r_text = str(rr.get('text') or '')
                    if r_end <= r_start:
                        continue
                    ranges.append({
                        'paraIdx': r_pidx, 'startOffset': r_start,
                        'endOffset': r_end, 'text': r_text,
                    })
            quote = (body.get('quote') or '').strip()
            if not quote and ranges:
                quote = '\n'.join(r['text'] for r in ranges).strip()
            if not body.get('bookId') or not quote:
                return self._send_json({'error': '缺少 bookId 或原文 quote'}, 400)
            first = ranges[0] if ranges else None
            item = {
                'id': uuid.uuid4().hex[:12],
                'bookId': body['bookId'],
                'chapterIdx': int(body.get('chapterIdx', 0)),
                'chapterTitle': body.get('chapterTitle', ''),
                'paraIdx': int(first['paraIdx'] if first else body.get('paraIdx', 0)),
                'startOffset': int(first['startOffset'] if first else body.get('startOffset', 0)),
                'endOffset': int(first['endOffset'] if first else body.get('endOffset', len(quote))),
                'quote': quote,
                'color': body.get('color', 'blue') if body.get('color') in ('amber', 'sage', 'blue', 'red', 'coral') else 'blue',
                'note': (body.get('note') or '').strip(),
                'createdAt': int(time.time() * 1000),
            }
            if ranges:
                item['ranges'] = ranges
            with _LOCK:
                hl = _get_highlights()
                hl['items'].append(item)
                _save_highlights(hl)
            return self._send_json({'item': item}, 201)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_ink$', p)
        if m:
            bid = m.group(1)
            try:
                body = self._read_json()
                with _LOCK:
                    revs = _save_pdf_ink(bid, body if isinstance(body, dict) else {'pages': {}})
                return self._send_json({'ok': True, 'revs': revs})
            except Exception as e:
                return self._send_json({'error': f'保存笔迹失败：{e}'}, 400)

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_ink/page/(\d+)$', p)
        if m:
            bid, pno = m.group(1), int(m.group(2))
            try:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError('请求体必须是对象')
                saved = _save_pdf_ink_page(
                    bid, pno, body.get('page') or {}, int(body.get('baseRev', 0))
                )
                return self._send_json({
                    'ok': True, 'page': pno, 'rev': saved['rev'],
                    'savedAt': saved['updatedAt'],
                })
            except InkConflictError as e:
                return self._send_json({
                    'error': str(e), 'code': 'INK_CONFLICT', 'rev': e.current_rev,
                    'page': {
                        'strokes': e.current_page.get('strokes', []),
                        'texts': e.current_page.get('texts', []),
                    },
                }, 409)
            except Exception as e:
                return self._send_json({'error': f'保存批注页失败：{e}'}, 400)

        if p == '/api/storage/pick':
            try:
                chosen = _pick_folder_dialog(DATA_DIR)
                return self._send_json({'path': chosen})
            except Exception as e:
                return self._send_json({'error': f'无法打开文件夹选择框：{e}'}, 500)

        if p == '/api/storage/clear_cache':
            try:
                freed = _clear_caches()
                return self._send_json({'ok': True, 'freedBytes': freed, 'cacheBytes': 0})
            except Exception as e:
                return self._send_json({'error': f'清理缓存失败：{e}'}, 500)

        if p == '/api/storage':
            try:
                body = self._read_json()
                new_dir = body.get('dataDir') or ''
                migrate = bool(body.get('migrate', True))
                cleanup_old = bool(body.get('cleanupOld', False))
                final_dir = _switch_data_dir(new_dir, migrate=migrate, cleanup_old=cleanup_old)
                return self._send_json({'dataDir': final_dir, 'defaultDataDir': DEFAULT_DATA_DIR})
            except Exception as e:
                return self._send_json({'error': str(e)}, 400)

        if p == '/api/settings':
            body = self._read_json()
            with _LOCK:
                cur = _get_settings()
                cur.pop('aiApiKey', None)
                for k in DEFAULT_SETTINGS:
                    if k == 'aiApiKey':
                        continue
                    if k in body:
                        cur[k] = body[k]
                _save_json(SETTINGS_FILE, cur)
                if body.get('clearApiKey'):
                    _set_api_key('')
                elif 'aiApiKey' in body and str(body.get('aiApiKey') or '').strip():
                    _set_api_key(str(body.get('aiApiKey')).strip())
            return self._send_json({'settings': _get_public_settings()})

        if p == '/api/ai/chat':
            try:
                body = self._read_json()
                s = _get_settings()
                api_key = (body.get('apiKey') or s.get('aiApiKey') or '').strip()
                base_url = (body.get('baseUrl') or s.get('aiBaseUrl') or '').strip()
                model = (body.get('model') or s.get('aiModel') or '').strip()
                if not base_url or not model:
                    return self._send_json({'error': '请先在 AI 设置中填写 Base URL 和 Model'}, 400)
                messages = body.get('messages') or []
                if not messages:
                    return self._send_json({'error': '消息不能为空'}, 400)

                endpoint = _normalize_chat_url(base_url)
                payload = json.dumps({'model': model, 'messages': messages, 'temperature': 0.6}).encode('utf-8')
                headers = {'Content-Type': 'application/json', 'User-Agent': 'AuraReader/1.0'}
                if api_key:
                    headers['Authorization'] = f'Bearer {api_key}'
                req = urllib.request.Request(endpoint, data=payload, headers=headers, method='POST')
                with urllib.request.urlopen(req, timeout=90) as resp:
                    res_data = json.loads(resp.read().decode('utf-8'))
                reply = res_data['choices'][0]['message']['content']
                return self._send_json({'reply': reply})
            except urllib.error.HTTPError as e:
                detail = e.read().decode('utf-8', errors='replace')[:400]
                return self._send_json({'error': f'AI 接口报错 HTTP {e.code}: {detail}'}, 502)
            except Exception as e:
                return self._send_json({'error': f'AI 请求失败：{e}'}, 502)

        if p == '/api/ai/translate':
            try:
                body = self._read_json()
                text = (body.get('text') or '').strip()
                if not text:
                    return self._send_json({'error': '翻译文本为空'}, 400)
                s = _get_settings()
                api_key = (s.get('aiApiKey') or '').strip()
                base_url = (s.get('aiBaseUrl') or '').strip()
                model = (s.get('aiModel') or '').strip()
                if not base_url or not model:
                    return self._send_json({'error': '请先在 AI 聊书的「接口设置」中填写 Base URL 和 Model'}, 400)

                is_word = (
                    len(text) <= 32
                    and len(text.split()) <= 3
                    and not re.search(r'[.!?。！？；;:\n]', text)
                )
                sys_prompt = (
                    '你是精准简明的词典助手。直接给出该词或短语的音标（如有）、词性与最核心的中文释义（不超过3条），简洁清晰，不要寒暄或多余解释。'
                    if is_word else
                    '你是精准优雅的学术与文学翻译助手。将用户输入准确、自然、流畅地翻译为简体中文。直接输出译文，不要加任何前缀、引号或解释。'
                )

                endpoint = _normalize_chat_url(base_url)
                payload = json.dumps({
                    'model': model,
                    'messages': [
                        {'role': 'system', 'content': sys_prompt},
                        {'role': 'user', 'content': text},
                    ],
                    'temperature': 0.2,
                    'stream': True,
                }).encode('utf-8')
                headers = {'Content-Type': 'application/json', 'User-Agent': 'AuraReader/1.0'}
                if api_key:
                    headers['Authorization'] = f'Bearer {api_key}'

                req = urllib.request.Request(endpoint, data=payload, headers=headers, method='POST')
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.end_headers()

                def emit(obj):
                    chunk = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode('utf-8')
                    self.wfile.write(chunk)
                    self.wfile.flush()

                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        ctype = (resp.headers.get('Content-Type') or '').lower()
                        if 'application/json' in ctype:
                            raw = json.loads(resp.read().decode('utf-8'))
                            content = raw.get('choices', [{}])[0].get('message', {}).get('content', '')
                            if content:
                                emit({'delta': content})
                        else:
                            for raw_line in resp:
                                line = raw_line.decode('utf-8', errors='replace').strip()
                                if not line or not line.startswith('data:'):
                                    continue
                                data_str = line[5:].strip()
                                if data_str == '[DONE]':
                                    break
                                try:
                                    evt = json.loads(data_str)
                                    delta = evt.get('choices', [{}])[0].get('delta', {}).get('content')
                                    if delta:
                                        emit({'delta': delta})
                                except Exception:
                                    continue
                    emit({'done': True})
                except urllib.error.HTTPError as e:
                    detail = e.read().decode('utf-8', errors='replace')[:300]
                    emit({'error': f'翻译接口报错 HTTP {e.code}: {detail}'})
                except Exception as e:
                    emit({'error': f'翻译失败：{e}'})
                return
            except Exception as e:
                return self._send_json({'error': f'翻译请求失败：{e}'}, 500)

        if p == '/api/tts':
            try:
                body = self._read_json()
                text = (body.get('text') or '').strip()
                if not text:
                    return self._send_json({'error': '朗读文本为空'}, 400)
                s = _get_settings()
                voice = body.get('voice') or s.get('ttsVoice') or 'zh-CN-XiaoxiaoNeural'
                rate = body.get('rate') or s.get('ttsRate') or '+0%'
                key = hashlib.sha256(f'{voice}|{rate}|{text}'.encode('utf-8')).hexdigest()[:20]
                fname = f'{key}.mp3'
                out_path = os.path.join(TTS_CACHE_DIR, fname)
                if not os.path.exists(out_path):
                    asyncio.run(_synthesize_tts(text, voice, rate, out_path))
                return self._send_json({'url': f'/tts_cache/{fname}'})
            except Exception as e:
                return self._send_json({'error': f'Edge TTS 合成失败：{e}'}, 502)

        return self._send_json({'error': 'Not found'}, 404)

    def do_PATCH(self):
        if not self._check_local_origin():
            return
        p = urllib.parse.urlparse(self.path).path

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)$', p)
        if m:
            bid = m.group(1)
            body = self._read_json()
            with _LOCK:
                lib = _get_library()
                meta = next((b for b in lib['books'] if b['id'] == bid), None)
                if not meta:
                    return self._send_json({'error': '书籍不存在'}, 404)
                for k in ('title', 'author', 'status', 'tags', 'progress', 'lastReadAt'):
                    if k in body:
                        meta[k] = body[k]
                _save_json(LIBRARY_FILE, lib)
            return self._send_json({'book': meta})

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_ink/text/(\d+)/([^/]+)$', p)
        if m:
            bid, pno, tid = m.group(1), int(m.group(2)), urllib.parse.unquote(m.group(3))
            res = _delete_pdf_ink_text(bid, pno, tid)
            if not res.get('deleted'):
                return self._send_json({'error': '页边批注不存在'}, 404)
            return self._send_json(res)

        m = re.match(r'^/api/highlights/([a-zA-Z0-9_-]+)$', p)
        if m:
            hid = m.group(1)
            body = self._read_json()
            with _LOCK:
                hl = _get_highlights()
                item = next((x for x in hl['items'] if x['id'] == hid), None)
                if not item:
                    return self._send_json({'error': '划线记录不存在'}, 404)
                if 'note' in body:
                    item['note'] = (body['note'] or '').strip()
                if 'color' in body and body['color'] in ('amber', 'sage', 'blue', 'red', 'coral'):
                    item['color'] = body['color']
                if isinstance(body.get('ranges'), list):
                    ranges = []
                    for rr in body['ranges']:
                        if not isinstance(rr, dict):
                            continue
                        try:
                            r_pidx = int(rr.get('paraIdx', 0))
                            r_start = max(0, int(rr.get('startOffset', 0)))
                            r_end = int(rr.get('endOffset', r_start))
                        except (TypeError, ValueError):
                            continue
                        if r_end <= r_start:
                            continue
                        ranges.append({
                            'paraIdx': r_pidx, 'startOffset': r_start,
                            'endOffset': r_end, 'text': str(rr.get('text') or ''),
                        })
                    if ranges:
                        item['ranges'] = ranges
                        item['paraIdx'] = ranges[0]['paraIdx']
                        item['startOffset'] = ranges[0]['startOffset']
                        item['endOffset'] = ranges[0]['endOffset']
                _save_highlights(hl)
            return self._send_json({'item': item})

        return self._send_json({'error': 'Not found'}, 404)

    def do_DELETE(self):
        if not self._check_local_origin():
            return
        p = urllib.parse.urlparse(self.path).path

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)$', p)
        if m:
            bid = m.group(1)
            with _LOCK:
                lib = _get_library()
                meta = next((b for b in lib['books'] if b['id'] == bid), None)
                if not meta:
                    return self._send_json({'error': '书籍不存在'}, 404)
                lib['books'] = [b for b in lib['books'] if b['id'] != bid]
                _save_json(LIBRARY_FILE, lib)

                # Remove highlights for this book
                hl = _get_highlights()
                hl['items'] = [x for x in hl['items'] if x.get('bookId') != bid]
                _save_highlights(hl)

            # Remove files
            _PARSED_CACHE.pop(bid, None)
            fp = os.path.join(BOOKS_DIR, meta['filename'])
            if os.path.exists(fp):
                os.remove(fp)
            if meta.get('cover'):
                cp = os.path.join(COVERS_DIR, meta['cover'])
                if os.path.exists(cp):
                    os.remove(cp)
            pdf_cache = os.path.join(PDF_CACHE_DIR, bid)
            if os.path.isdir(pdf_cache):
                shutil.rmtree(pdf_cache, ignore_errors=True)
            ink_file = os.path.join(PDF_INK_DIR, f'{bid}.json')
            if os.path.exists(ink_file):
                os.remove(ink_file)
            if os.path.isdir(PDF_INK_DIR):
                legacy_prefix = f'{bid}.legacy-v1.bak'
                for fn in os.listdir(PDF_INK_DIR):
                    if fn == legacy_prefix or fn.startswith(legacy_prefix + '.'):
                        try:
                            os.remove(os.path.join(PDF_INK_DIR, fn))
                        except OSError:
                            pass
            ink_dir = _ink_book_dir(bid)
            if os.path.isdir(ink_dir):
                shutil.rmtree(ink_dir, ignore_errors=True)
            return self._send_json({'ok': True})

        m = re.match(r'^/api/books/([a-zA-Z0-9_-]+)/pdf_ink/text/(\d+)/([^/]+)$', p)
        if m:
            bid, pno, tid = m.group(1), int(m.group(2)), urllib.parse.unquote(m.group(3))
            res = _delete_pdf_ink_text(bid, pno, tid)
            if not res.get('deleted'):
                return self._send_json({'error': '页边批注不存在'}, 404)
            return self._send_json(res)

        m = re.match(r'^/api/highlights/([a-zA-Z0-9_-]+)$', p)
        if m:
            hid = m.group(1)
            with _LOCK:
                hl = _get_highlights()
                before = len(hl['items'])
                hl['items'] = [x for x in hl['items'] if x['id'] != hid]
                _save_highlights(hl)
            if len(hl['items']) == before:
                return self._send_json({'error': '划线记录不存在'}, 404)
            return self._send_json({'ok': True})

        return self._send_json({'error': 'Not found'}, 404)


def main():
    port = int(os.environ.get('AURA_PORT', '17865'))
    server = ThreadingHTTPServer(('127.0.0.1', port), ReaderHandler)
    print(f'AuraReader running at http://127.0.0.1:{port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
