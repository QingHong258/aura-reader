import html
import os
import posixpath
import re
import urllib.parse
import zipfile
from html.parser import HTMLParser
import xml.etree.ElementTree as ET


def _strip_ns(tag: str) -> str:
    return tag.split('}', 1)[-1] if '}' in tag else tag


def _read_text_auto(raw: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-8', 'utf-16', 'gb18030'):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode('utf-8', errors='replace')


def _clean_ws(s: str) -> str:
    return re.sub(r'[ \t\r\f\v]+', ' ', s).strip()


class _ChapterHTMLSanitizer(HTMLParser):
    """Extracts clean, safe block-level HTML with sequential data-pidx attributes."""

    SKIP_TAGS = {'script', 'style', 'head', 'title', 'meta', 'link', 'noscript'}
    BLOCK_TAGS = {'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'li', 'pre'}
    INLINE_ALLOW = {'em', 'i', 'strong', 'b', 'code', 'sub', 'sup', 'br'}

    def __init__(self, img_resolver=None):
        super().__init__(convert_charrefs=True)
        self.img_resolver = img_resolver
        self.skip_depth = 0
        self.blocks = []  # list of dict(tag, html, text)
        self.cur_tag = None
        self.cur_parts = []
        self.cur_text = []
        self.cur_anchors = []
        self.pending_anchors = []

    def _flush(self):
        if self.cur_tag is None:
            return
        raw_text = _clean_ws(''.join(self.cur_text))
        raw_html = ''.join(self.cur_parts).strip()
        if raw_text:
            anchors = self.pending_anchors + self.cur_anchors
            self.blocks.append({
                'tag': self.cur_tag,
                'html': raw_html,
                'text': raw_text,
                'anchors': anchors,
            })
            self.pending_anchors = []
        elif self.cur_anchors:
            self.pending_anchors.extend(self.cur_anchors)
        self.cur_tag = None
        self.cur_parts = []
        self.cur_text = []
        self.cur_anchors = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        for k, v in attrs:
            if k and k.lower() == 'id' and v and v.strip():
                aid = v.strip()
                if self.cur_tag is not None:
                    self.cur_anchors.append(aid)
                else:
                    self.pending_anchors.append(aid)
        if t in ('img', 'image') and self.img_resolver:
            amap = {k.lower(): v for k, v in attrs if k and v}
            src = amap.get('src') or amap.get('xlink:href') or amap.get('href') or ''
            alt = amap.get('alt') or ''
            resolved = self.img_resolver(src)
            if resolved:
                self._flush()
                self.blocks.append({
                    'non_para': True,
                    'tag': 'figure',
                    'html': (
                        f'<figure class="epub-fig">'
                        f'<img class="epub-img" loading="lazy" src="{resolved}" '
                        f'alt="{html.escape(alt, quote=True)}" />'
                        f'</figure>'
                    ),
                    'text': '',
                })
            return
        if t in self.BLOCK_TAGS:
            self._flush()
            self.cur_tag = t
            return
        if t == 'div' and self.cur_tag is None:
            return
        if t in self.INLINE_ALLOW and self.cur_tag is not None:
            if t == 'br':
                self.cur_parts.append('<br>')
                self.cur_text.append(' ')
            else:
                self.cur_parts.append(f'<{t}>')

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self.SKIP_TAGS:
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if self.skip_depth > 0:
            return
        if t in self.BLOCK_TAGS and self.cur_tag == t:
            self._flush()
            return
        if t in self.INLINE_ALLOW and t != 'br' and self.cur_tag is not None:
            self.cur_parts.append(f'</{t}>')

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        if not data:
            return
        if self.cur_tag is None:
            if data.strip():
                self.cur_tag = 'p'
            else:
                return
        self.cur_parts.append(html.escape(data))
        self.cur_text.append(data)

    def finalize(self):
        self._flush()
        return self.blocks


def _blocks_to_html_and_paras(blocks):
    out_html = []
    paras = []
    pidx = 0
    for b in blocks:
        if b.get('non_para'):
            out_html.append(b['html'])
            continue
        tag = b['tag']
        if tag not in ('p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'li', 'pre'):
            tag = 'p'
        cls = 'r-block'
        if tag.startswith('h'):
            cls += ' r-heading'
        elif tag == 'blockquote':
            cls += ' r-quote'
        out_html.append(f'<{tag} class="{cls}" data-pidx="{pidx}">{b["html"]}</{tag}>')
        paras.append({'idx': pidx, 'text': b['text'], 'tag': tag})
        pidx += 1
    return '\n'.join(out_html), paras


def parse_epub(file_path: str, book_id: str, covers_dir: str, default_title: str = ''):
    chapters = []
    title = default_title or os.path.splitext(os.path.basename(file_path))[0]
    author = '未知作者'
    cover_file = None

    with zipfile.ZipFile(file_path, 'r') as zf:
        names = set(zf.namelist())

        # 1. Find OPF path
        opf_path = None
        if 'META-INF/container.xml' in names:
            c_root = ET.fromstring(zf.read('META-INF/container.xml'))
            for el in c_root.iter():
                if _strip_ns(el.tag) == 'rootfile' and el.attrib.get('full-path'):
                    opf_path = el.attrib['full-path']
                    break
        if not opf_path or opf_path not in names:
            for n in names:
                if n.lower().endswith('.opf'):
                    opf_path = n
                    break
        if not opf_path:
            raise ValueError('无效的 EPUB 文件：未找到 OPF 清单')

        opf_dir = posixpath.dirname(opf_path)
        opf_root = ET.fromstring(zf.read(opf_path))

        def _norm_epub_href(base_dir: str, raw_path: str) -> str:
            joined = posixpath.normpath(posixpath.join(base_dir, raw_path))
            if joined in names:
                return joined
            unq = posixpath.normpath(posixpath.join(base_dir, urllib.parse.unquote(raw_path)))
            return unq if unq in names else joined

        manifest = {}  # id -> dict(href, media_type, properties)
        spine_ids = []
        cover_id = None
        titles = []
        creators = []

        for el in opf_root.iter():
            tag = _strip_ns(el.tag)
            if tag == 'title' and el.text and el.text.strip():
                titles.append(el.text.strip())
            elif tag == 'creator' and el.text and el.text.strip():
                creators.append(el.text.strip())
            elif tag == 'meta' and el.attrib.get('name') == 'cover' and el.attrib.get('content'):
                cover_id = el.attrib['content']
            elif tag == 'item' and el.attrib.get('id') and el.attrib.get('href'):
                manifest[el.attrib['id']] = {
                    'href': _norm_epub_href(opf_dir, el.attrib['href'].split('#', 1)[0]),
                    'media_type': el.attrib.get('media-type', ''),
                    'properties': el.attrib.get('properties', ''),
                }
            elif tag == 'itemref' and el.attrib.get('idref'):
                spine_ids.append(el.attrib['idref'])

        if titles:
            title = titles[0]
        if creators:
            author = '、'.join(creators)

        # 2. Extract cover image
        cover_item = None
        if cover_id and cover_id in manifest:
            cover_item = manifest[cover_id]
        else:
            for item in manifest.values():
                if 'cover-image' in item['properties'] or (
                    item['media_type'].startswith('image/') and 'cover' in item['href'].lower()
                ):
                    cover_item = item
                    break
        if cover_item and cover_item['href'] in names:
            ext = os.path.splitext(cover_item['href'])[1].lower()
            if ext not in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
                ext = '.jpg'
            cover_name = f'{book_id}{ext}'
            os.makedirs(covers_dir, exist_ok=True)
            with open(os.path.join(covers_dir, cover_name), 'wb') as cf:
                cf.write(zf.read(cover_item['href']))
            cover_file = cover_name

        # 3. Map TOC labels (href -> label) and preserve multi-level NCX outline tree
        toc_labels = {}
        raw_epub_outline = []
        ncx_item = next((i for i in manifest.values() if 'ncx' in i['media_type'] or i['href'].lower().endswith('.ncx')), None)
        if ncx_item and ncx_item['href'] in names:
            try:
                ncx_dir = posixpath.dirname(ncx_item['href'])
                ncx_root = ET.fromstring(zf.read(ncx_item['href']))

                def _walk_navpoints(parent_el, depth=1):
                    out_nodes = []
                    for el in parent_el:
                        if _strip_ns(el.tag) != 'navPoint':
                            continue
                        label_txt = None
                        src_href = None
                        src_frag = ''
                        for ch in el:
                            ct = _strip_ns(ch.tag)
                            if ct == 'navLabel':
                                for t_el in ch.iter():
                                    if _strip_ns(t_el.tag) == 'text' and t_el.text and t_el.text.strip():
                                        label_txt = _clean_ws(t_el.text)
                                        break
                            elif ct == 'content' and ch.attrib.get('src'):
                                parts = ch.attrib['src'].split('#', 1)
                                src_href = _norm_epub_href(ncx_dir, parts[0])
                                src_frag = urllib.parse.unquote(parts[1]).strip() if len(parts) > 1 else ''
                        if src_href and label_txt and src_href not in toc_labels:
                            toc_labels[src_href] = label_txt
                        children = _walk_navpoints(el, depth + 1)
                        if label_txt and (src_href or children):
                            out_nodes.append({
                                'title': label_txt[:100],
                                'href': src_href or '',
                                'frag': src_frag,
                                'level': depth,
                                'children': children,
                            })
                    return out_nodes

                nav_map = next((el for el in ncx_root if _strip_ns(el.tag) == 'navMap'), None)
                if nav_map is not None:
                    raw_epub_outline = _walk_navpoints(nav_map, 1)
            except Exception:
                pass

        # EPUB3 nav fallback
        nav_item = next((i for i in manifest.values() if 'nav' in i['properties'].split()), None)
        if nav_item and nav_item['href'] in names:
            try:
                nav_dir = posixpath.dirname(nav_item['href'])
                nav_html = _read_text_auto(zf.read(nav_item['href']))
                use_nav_outline = not raw_epub_outline
                for m in re.finditer(r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', nav_html, re.S | re.I):
                    parts = m.group(1).split('#', 1)
                    href = _norm_epub_href(nav_dir, parts[0])
                    frag = urllib.parse.unquote(parts[1]).strip() if len(parts) > 1 else ''
                    lbl = _clean_ws(re.sub(r'<[^>]+>', '', html.unescape(m.group(2))))
                    if href and lbl and href not in toc_labels:
                        toc_labels[href] = lbl
                    if use_nav_outline and href and lbl:
                        raw_epub_outline.append({
                            'title': lbl[:100],
                            'href': href,
                            'frag': frag,
                            'level': 1,
                            'children': [],
                        })
            except Exception:
                pass

        # 4. Parse spine chapters
        names_lower = {n.lower(): n for n in names}
        href_to_ch_idx = {}
        ch_anchors = {}  # ch_idx -> { anchor_id: paraIdx }
        for idref in spine_ids:
            item = manifest.get(idref)
            if not item or item['href'] not in names:
                continue
            if 'xhtml' not in item['media_type'] and 'html' not in item['media_type'] and not item['href'].lower().endswith(('.xhtml', '.html', '.htm')):
                continue
            ch_dir = posixpath.dirname(item['href'])

            def _resolve_epub_img(raw_src, _dir=ch_dir):
                s = (raw_src or '').strip()
                if not s or s.startswith(('http://', 'https://', 'data:', '#')):
                    return None
                s = urllib.parse.unquote(s.split('#', 1)[0].split('?', 1)[0])
                cand = posixpath.normpath(posixpath.join(_dir, s)).lstrip('/')
                hit = cand if cand in names else names_lower.get(cand.lower())
                if not hit:
                    return None
                return f'/api/books/{book_id}/epub_res?path=' + urllib.parse.quote(hit, safe='/')

            raw_html = _read_text_auto(zf.read(item['href']))
            parser = _ChapterHTMLSanitizer(img_resolver=_resolve_epub_img)
            parser.feed(raw_html)
            blocks = parser.finalize()
            if not blocks:
                continue
            ch_title = toc_labels.get(item['href'])
            if not ch_title:
                first_h = next((b['text'] for b in blocks if b['tag'] in ('h1', 'h2', 'h3') and b.get('text')), None)
                ch_title = first_h[:60] if first_h else f'第 {len(chapters) + 1} 节'
            ch_html, paras = _blocks_to_html_and_paras(blocks)
            ch_idx = len(chapters)
            href_to_ch_idx[item['href']] = ch_idx
            amap = {}
            p_cur = 0
            for blk in blocks:
                if blk.get('non_para'):
                    continue
                for aid in blk.get('anchors') or ():
                    if aid not in amap:
                        amap[aid] = p_cur
                p_cur += 1
            ch_anchors[ch_idx] = amap
            chapters.append({
                'idx': ch_idx,
                'title': ch_title,
                'html': ch_html,
                'paras': paras,
                'charCount': sum(len(p['text']) for p in paras),
            })

    if not chapters:
        raise ValueError('未能从 EPUB 中提取到可读正文内容')

    # Map EPUB outline tree to chapter indices (and intra-chapter anchor paraIdx)
    _oid = [0]
    def _bind_epub_outline(nodes):
        bound = []
        for nd in nodes:
            children = _bind_epub_outline(nd.get('children') or [])
            cidx = href_to_ch_idx.get(nd.get('href', ''))
            if cidx is None and children:
                cidx = children[0]['chapterIdx']
            if cidx is None:
                continue
            _oid[0] += 1
            entry = {
                'id': f'e{_oid[0]}',
                'title': nd['title'],
                'level': nd['level'],
                'chapterIdx': cidx,
                'children': children,
            }
            frag = nd.get('frag') or ''
            if frag and frag in ch_anchors.get(cidx, {}):
                entry['paraIdx'] = ch_anchors[cidx][frag]
            bound.append(entry)
        return bound

    epub_outline = _bind_epub_outline(raw_epub_outline)
    has_nested = any(n['children'] for n in epub_outline)
    has_anchor = any('paraIdx' in n for n in epub_outline)
    if not (has_nested or has_anchor or len(epub_outline) > len(chapters)):
        epub_outline = []

    return {
        'title': title,
        'author': author,
        'format': 'EPUB',
        'cover': cover_file,
        'chapters': chapters,
        'outline': epub_outline,
    }


def parse_txt(file_path: str, default_title: str = ''):
    title = default_title or os.path.splitext(os.path.basename(file_path))[0]
    with open(file_path, 'rb') as f:
        text = _read_text_auto(f.read())
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')

    heading_re = re.compile(
        r'^\s*(第[零一二三四五六七八九十百千万0-9]+[章节回卷部篇集][\s：:、.．·-]*.*|Chapter\s+\d+.*|CHAPTER\s+\d+.*|序章|序言|前言|引言|尾声|后记|番外.*)\s*$'
    )

    sections = []
    cur_title = '正文'
    cur_lines = []
    has_headings = False

    for line in lines:
        s = line.strip()
        if s and len(s) <= 60 and heading_re.match(s):
            if any(x.strip() for x in cur_lines):
                sections.append((cur_title, cur_lines))
            cur_title = s
            cur_lines = []
            has_headings = True
        else:
            cur_lines.append(line)
    if any(x.strip() for x in cur_lines):
        sections.append((cur_title, cur_lines))

    # If no headings and file is long, chunk into ~6000-char readable chapters
    if not has_headings and sections:
        _, all_lines = sections[0]
        chunks = []
        buf = []
        buf_len = 0
        for ln in all_lines:
            buf.append(ln)
            buf_len += len(ln)
            if buf_len >= 6000 and ln.strip() == '':
                chunks.append((f'第 {len(chunks) + 1} 节', buf))
                buf = []
                buf_len = 0
        if any(x.strip() for x in buf):
            chunks.append((f'第 {len(chunks) + 1} 节', buf))
        sections = chunks

    chapters = []
    for ch_title, sec_lines in sections:
        blocks = []
        if ch_title and ch_title != '正文':
            blocks.append({'tag': 'h2', 'html': html.escape(ch_title), 'text': ch_title})
        for ln in sec_lines:
            s = ln.strip()
            if s:
                blocks.append({'tag': 'p', 'html': html.escape(s), 'text': s})
        if not blocks:
            continue
        ch_html, paras = _blocks_to_html_and_paras(blocks)
        chapters.append({
            'idx': len(chapters),
            'title': ch_title,
            'html': ch_html,
            'paras': paras,
            'charCount': sum(len(p['text']) for p in paras),
        })

    if not chapters:
        raise ValueError('TXT 文件为空')

    return {
        'title': title,
        'author': '本地导入',
        'format': 'TXT',
        'cover': None,
        'chapters': chapters,
    }


def _md_inline(s: str) -> str:
    esc = html.escape(s)
    esc = re.sub(r'`([^`]+)`', r'<code>\1</code>', esc)
    esc = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', esc)
    esc = re.sub(r'\*([^*]+)\*', r'<em>\1</em>', esc)
    return esc


def parse_md(file_path: str, default_title: str = ''):
    title = default_title or os.path.splitext(os.path.basename(file_path))[0]
    with open(file_path, 'rb') as f:
        text = _read_text_auto(f.read())
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    lines = text.split('\n')

    # Split into chapters on H1 or H2 headings (prefer H1 if multiple, else H2)
    h1_count = sum(1 for ln in lines if re.match(r'^#\s+', ln))
    split_pat = r'^#\s+(.+)$' if h1_count >= 2 else r'^#{1,2}\s+(.+)$'

    sections = []
    cur_title = title
    cur_lines = []
    for ln in lines:
        m = re.match(split_pat, ln)
        if m:
            if any(x.strip() for x in cur_lines):
                sections.append((cur_title, cur_lines))
            cur_title = m.group(1).strip()
            cur_lines = [ln]
        else:
            cur_lines.append(ln)
    if any(x.strip() for x in cur_lines):
        sections.append((cur_title, cur_lines))

    chapters = []
    for ch_title, sec_lines in sections:
        blocks = []
        in_code = False
        code_buf = []
        for ln in sec_lines:
            if ln.strip().startswith('```'):
                if in_code:
                    txt = '\n'.join(code_buf)
                    blocks.append({'tag': 'pre', 'html': f'<code>{html.escape(txt)}</code>', 'text': txt})
                    code_buf = []
                    in_code = False
                else:
                    in_code = True
                continue
            if in_code:
                code_buf.append(ln)
                continue
            s = ln.strip()
            if not s or re.match(r'^[-*_]{3,}$', s):
                continue
            hm = re.match(r'^(#{1,6})\s+(.+)$', s)
            if hm:
                lvl = len(hm.group(1))
                htxt = hm.group(2).strip()
                blocks.append({'tag': f'h{lvl}', 'html': _md_inline(htxt), 'text': htxt})
            elif s.startswith('>'):
                qt = s.lstrip('>').strip()
                if qt:
                    blocks.append({'tag': 'blockquote', 'html': _md_inline(qt), 'text': qt})
            elif re.match(r'^[-*+]\s+', s):
                lt = re.sub(r'^[-*+]\s+', '', s)
                blocks.append({'tag': 'li', 'html': _md_inline(lt), 'text': lt})
            else:
                blocks.append({'tag': 'p', 'html': _md_inline(s), 'text': s})
        if not blocks:
            continue
        ch_html, paras = _blocks_to_html_and_paras(blocks)
        chapters.append({
            'idx': len(chapters),
            'title': ch_title,
            'html': ch_html,
            'paras': paras,
            'charCount': sum(len(p['text']) for p in paras),
        })

    if not chapters:
        raise ValueError('Markdown 文件为空')

    return {
        'title': title,
        'author': '本地导入',
        'format': 'MD',
        'cover': None,
        'chapters': chapters,
    }


_CJK_RE = re.compile(r'[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]')
_PAGE_NUM_RE = re.compile(r'^(?:[-—·•\s]*\d+[-—·•\s]*|第\s*\d+\s*页|Page\s*\d+(?:\s*of\s*\d+)?)$', re.I)


def _join_pdf_lines(lines):
    out = ''
    for raw in lines:
        s = _clean_ws(raw)
        if not s:
            continue
        if not out:
            out = s
            continue
        if out.endswith(('-', '\u00ad')) and len(out) >= 2 and out[-2].isalpha() and s[0].isalpha():
            out = out[:-1] + s
        elif _CJK_RE.search(out[-1]) or _CJK_RE.search(s[0]):
            out += s
        else:
            out += ' ' + s
    return out


def parse_pdf_chapter(file_path: str, book_id: str, ch_stub: dict, body_size: float = 11.0):
    import pymupdf

    p_start = int(ch_stub['pageStart'])
    p_end = int(ch_stub['pageEnd'])
    ch_title = ch_stub['title']
    ch_idx = int(ch_stub['idx'])

    blocks = []
    multi_page = (p_end > p_start)
    with pymupdf.open(file_path) as doc:
        page_count = len(doc)
        p_start = max(0, min(p_start, page_count - 1))
        p_end = max(p_start, min(p_end, page_count - 1))

        for pno in range(p_start, p_end + 1):
            page = doc[pno]
            page_h = page.rect.height or 800.0
            pdict = page.get_text('dict', sort=True)

            page_blocks = []
            page_chars = 0
            for blk in pdict.get('blocks', []):
                if blk.get('type') != 0:
                    continue
                bbox = blk.get('bbox') or (0, 0, 0, 0)
                x0, y0, x1, y1 = bbox
                line_texts = []
                sz_sum = 0.0
                sz_weight = 0
                first_x0 = None
                last_x1 = x1
                for ln in blk.get('lines', []):
                    lparts = []
                    for sp in ln.get('spans', []):
                        t = sp.get('text') or ''
                        if t:
                            lparts.append(t)
                            ts = t.strip()
                            if ts:
                                sp_sz = float(sp.get('size') or 0)
                                if sp_sz > 0:
                                    sz_sum += sp_sz * len(ts)
                                    sz_weight += len(ts)
                    lt = ''.join(lparts).strip()
                    if lt:
                        line_texts.append(lt)
                        lbbox = ln.get('bbox')
                        if lbbox:
                            if first_x0 is None:
                                first_x0 = lbbox[0]
                            last_x1 = lbbox[2]
                merged = _join_pdf_lines(line_texts)
                if not merged:
                    continue
                in_margin = (y1 < page_h * 0.065) or (y0 > page_h * 0.935)
                if _PAGE_NUM_RE.match(merged) or (in_margin and len(merged) <= 40):
                    continue

                # Deduplicate overlapping double-OCR text layers at the same bbox
                is_dup = False
                for prev_b in page_blocks:
                    ov_x = min(x1, prev_b['x1']) - max(x0, prev_b['x0'])
                    ov_y = min(y1, prev_b['y1']) - max(y0, prev_b['y0'])
                    if ov_x > 0 and ov_y > 0:
                        min_w = max(1.0, min(x1 - x0, prev_b['x1'] - prev_b['x0']))
                        min_h = max(1.0, min(y1 - y0, prev_b['y1'] - prev_b['y0']))
                        if (ov_x / min_w) >= 0.55 and (ov_y / min_h) >= 0.55:
                            is_dup = True
                            break
                if is_dup:
                    continue

                avg_sz = (sz_sum / sz_weight) if sz_weight else body_size
                tag = 'p'
                if (
                    len(merged) <= 80
                    and (len(merged) >= 2 or _CJK_RE.search(merged))
                    and avg_sz >= body_size * 1.24
                    and not merged.endswith(('。', '.', '；', ';', '，', ','))
                ):
                    tag = 'h2' if avg_sz >= body_size * 1.45 else 'h3'
                page_blocks.append({
                    'tag': tag,
                    'text': merged,
                    'sz': avg_sz,
                    'x0': x0, 'y0': y0, 'x1': x1, 'y1': y1,
                    'first_x0': first_x0 if first_x0 is not None else x0,
                    'last_x1': last_x1,
                })
                page_chars += len(merged)

            # Reattach large single-letter drop-caps
            drop_indices = []
            for idx_b, db in enumerate(page_blocks):
                if len(db['text']) == 1 and db['text'].isalpha() and db['sz'] >= body_size * 2.0:
                    for cand in page_blocks:
                        if cand is db or cand['tag'] != 'p':
                            continue
                        if (
                            abs(cand['y0'] - db['y0']) <= db['sz'] * 0.6
                            and 0 <= (cand['first_x0'] - db['x1']) <= db['sz'] * 0.8
                        ):
                            cand['text'] = db['text'] + cand['text']
                            cand['x0'] = min(cand['x0'], db['x0'])
                            cand['first_x0'] = min(cand['first_x0'], db['x0'])
                            drop_indices.append(idx_b)
                            break
            if drop_indices:
                drop_set = set(drop_indices)
                page_blocks = [b for i, b in enumerate(page_blocks) if i not in drop_set]

            # Merge consecutive split PDF blocks that belong to the same paragraph
            if len(page_blocks) >= 2:
                p_only = [b for b in page_blocks if b['tag'] == 'p']
                page_left = min((b['x0'] for b in p_only), default=0.0)
                page_right = max((b['x1'] for b in p_only), default=0.0)
                gaps = [
                    page_blocks[i]['y0'] - page_blocks[i - 1]['y1']
                    for i in range(1, len(page_blocks))
                    if page_blocks[i]['tag'] == 'p' and page_blocks[i - 1]['tag'] == 'p'
                    and -4.0 <= (page_blocks[i]['y0'] - page_blocks[i - 1]['y1']) <= body_size * 2.6
                ]
                gaps.sort()
                normal_gap = gaps[len(gaps) // 2] if gaps else body_size * 0.8

                merged_blocks = []
                for cur in page_blocks:
                    if merged_blocks:
                        prev = merged_blocks[-1]
                        gap = cur['y0'] - prev['y1']
                        same_size = abs(cur['sz'] - prev['sz']) <= max(1.5, prev['sz'] * 0.15)
                        close_y = -4.0 <= gap <= max(prev['sz'] * 1.85, normal_gap * 1.38)
                        not_indented = cur['first_x0'] <= page_left + prev['sz'] * 1.2
                        ends_sent = prev['text'].endswith(('。', '！', '？', '.', '!', '?', '”', '’', '』', '」', '…', '：', ':'))
                        reached_right = prev['last_x1'] >= page_right - prev['sz'] * 2.8
                        if (
                            prev['tag'] == 'p' and cur['tag'] == 'p'
                            and same_size and close_y and not_indented
                            and (not ends_sent or reached_right)
                        ):
                            prev['text'] = _join_pdf_lines([prev['text'], cur['text']])
                            prev['y1'] = max(prev['y1'], cur['y1'])
                            prev['x1'] = max(prev['x1'], cur['x1'])
                            prev['last_x1'] = cur['last_x1']
                            continue
                    merged_blocks.append(cur)
                page_blocks = merged_blocks

            page_blocks = [
                {'tag': b['tag'], 'html': html.escape(b['text']), 'text': b['text']}
                for b in page_blocks
            ]

            if page_chars < 15:
                blocks.append({
                    'non_para': True,
                    'html': (
                        f'<figure class="pdf-scan-page" data-scan-page="{pno}">'
                        f'<img class="pdf-scan-img" src="/api/books/{book_id}/pdf_page/{pno}" '
                        f'loading="lazy" alt="第 {pno + 1} 页" />'
                        f'<div class="pdf-side-pill">'
                        f'<span>P.{pno + 1}</span>'
                        f'<button class="page-note-btn" data-page-note="{pno}" title="记录第 {pno + 1} 页笔记">✎</button>'
                        f'</div>'
                        f'</figure>'
                    ),
                })
            else:
                if multi_page:
                    blocks.append({
                        'non_para': True,
                        'html': f'<div class="pdf-page-mark" data-page="{pno}">第 {pno + 1} 页</div>',
                    })
                blocks.extend(page_blocks)

    ch_html, paras = _blocks_to_html_and_paras(blocks)
    return {
        'idx': ch_idx,
        'title': ch_title,
        'html': ch_html,
        'paras': paras,
        'charCount': sum(len(p['text']) for p in paras),
        'pageStart': p_start,
        'pageEnd': p_end,
        'lazy': False,
    }


def parse_pdf(file_path: str, book_id: str, covers_dir: str, default_title: str = ''):
    try:
        import pymupdf
    except ImportError as exc:
        raise ValueError('未安装 PyMuPDF（pymupdf），无法解析 PDF 文件') from exc

    title = default_title or os.path.splitext(os.path.basename(file_path))[0]
    author = '本地导入'
    cover_file = None

    with pymupdf.open(file_path) as doc:
        page_count = len(doc)
        if page_count == 0:
            raise ValueError('PDF 文件没有任何页面')

        meta = doc.metadata or {}
        meta_title = (meta.get('title') or '').strip()
        if meta_title.lower().startswith('microsoft word - '):
            meta_title = meta_title[17:].strip()
        meta_title = re.sub(r'\.(?:docx?|pdf|wps)$', '', meta_title, flags=re.I).strip()
        if meta_title and meta_title.lower() not in ('untitled', 'document', 'microsoft word'):
            title = meta_title
        meta_author = (meta.get('author') or '').strip()
        if meta_author:
            author = meta_author

        # Render page 1 as cover thumbnail only if not already cached on disk
        cover_name = f'{book_id}.png'
        cover_path = os.path.join(covers_dir, cover_name)
        if os.path.isfile(cover_path):
            cover_file = cover_name
        else:
            try:
                p0 = doc[0]
                scale = max(0.3, min(2.0, 360.0 / max(1.0, p0.rect.width)))
                pix = p0.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                os.makedirs(covers_dir, exist_ok=True)
                pix.save(cover_path)
                cover_file = cover_name
            except Exception:
                cover_file = None

        # Fast sample (~12 pages) for median body font size + layout classification
        sample_sizes = []
        sampled_n = 0
        scanned_pages = 0
        landscape_pages = 0
        twocol_pages = 0
        step = max(1, page_count // 12)
        for pno in range(0, page_count, step):
            pg = doc[pno]
            pw, ph = pg.rect.width, pg.rect.height
            sampled_n += 1
            if pw > ph * 1.08:
                landscape_pages += 1
            pdict = pg.get_text('dict')
            page_chars = 0
            left_cols = 0
            right_cols = 0
            for blk in pdict.get('blocks', []):
                if blk.get('type') != 0:
                    continue
                blk_chars = 0
                for ln in blk.get('lines', []):
                    for sp in ln.get('spans', []):
                        txt = (sp.get('text') or '').strip()
                        sz = sp.get('size') or 0
                        if txt:
                            blk_chars += len(txt)
                            if sz > 4:
                                sample_sizes.extend([round(sz, 1)] * min(len(txt), 15))
                page_chars += blk_chars
                if blk_chars >= 20 and pw > 0:
                    bx0, _, bx1, _ = blk.get('bbox', (0, 0, 0, 0))
                    if (bx1 - bx0) < pw * 0.52:
                        if bx1 < pw * 0.54:
                            left_cols += 1
                        elif bx0 > pw * 0.46:
                            right_cols += 1
            if page_chars < 40:
                scanned_pages += 1
            if left_cols >= 2 and right_cols >= 2:
                twocol_pages += 1
        if sample_sizes:
            sample_sizes.sort()
            body_size = sample_sizes[len(sample_sizes) // 2]
        else:
            body_size = 11.0
        default_view_mode = (
            'original'
            if sampled_n > 0 and (
                scanned_pages >= sampled_n * 0.5
                or landscape_pages >= sampled_n * 0.5
                or twocol_pages >= sampled_n * 0.4
            )
            else 'reflow'
        )

        # Build chapter page ranges from PDF bookmarks (TOC) or 10-page chunks
        raw_toc = doc.get_toc() or []
        valid_toc = [
            (lvl, _clean_ws(lbl), pg - 1)
            for lvl, lbl, pg in raw_toc
            if lbl and _clean_ws(lbl) and isinstance(pg, int) and 1 <= pg <= page_count
        ]
        lvl1 = [x for x in valid_toc if x[0] == 1]
        lvl12 = [x for x in valid_toc if x[0] <= 2]
        chosen = lvl1 if len(lvl1) >= 2 else (lvl12 if len(lvl12) >= 2 else valid_toc)

        starts = []
        seen_pages = set()
        for _, lbl, p0_idx in chosen:
            if p0_idx not in seen_pages:
                seen_pages.add(p0_idx)
                starts.append((p0_idx, lbl))
        starts.sort(key=lambda x: x[0])

        raw_sections = []
        if len(starts) >= 2:
            if starts[0][0] > 0:
                raw_sections.append(('封面与前言', 0, starts[0][0] - 1))
            for i, (st, lbl) in enumerate(starts):
                ed = (starts[i + 1][0] - 1) if i + 1 < len(starts) else (page_count - 1)
                if ed < st:
                    ed = st
                raw_sections.append((lbl[:80], st, ed))
        else:
            chunk = 10
            for st in range(0, page_count, chunk):
                ed = min(page_count - 1, st + chunk - 1)
                lbl = f'第 {st + 1} 页' if st == ed else f'第 {st + 1}–{ed + 1} 页'
                raw_sections.append((lbl, st, ed))

        # Sub-chunk overly long chapters (> 25 pages) into 20-page sections for instant loading
        sections = []
        for lbl, st, ed in raw_sections:
            span = ed - st + 1
            if span <= 25:
                sections.append((lbl, st, ed))
            else:
                part_size = 20
                part_no = 1
                for sub_st in range(st, ed + 1, part_size):
                    sub_ed = min(ed, sub_st + part_size - 1)
                    sections.append((f'{lbl} ({part_no})', sub_st, sub_ed))
                    part_no += 1

        chapters = []
        for idx, (ch_title, p_start, p_end) in enumerate(sections):
            chapters.append({
                'idx': idx,
                'title': ch_title,
                'html': '',
                'paras': [],
                'charCount': 0,
                'pageStart': p_start,
                'pageEnd': p_end,
                'lazy': True,
            })

        # Build multi-level outline tree decoupled from 20-page lazy chunks
        def _owner_chapter(pno: int) -> int:
            for c in chapters:
                if c['pageStart'] <= pno <= c['pageEnd']:
                    return c['idx']
            return 0

        pdf_outline = []
        stack = []  # list of (level, node)
        for i, (lvl, lbl, p0_idx) in enumerate(valid_toc):
            node = {
                'id': f'p{i + 1}',
                'title': lbl[:100],
                'level': max(1, int(lvl)),
                'pageIdx': p0_idx,
                'chapterIdx': _owner_chapter(p0_idx),
                'children': [],
            }
            while stack and stack[-1][0] >= node['level']:
                stack.pop()
            if stack:
                stack[-1][1]['children'].append(node)
            else:
                pdf_outline.append(node)
            stack.append((node['level'], node))

    if not chapters:
        raise ValueError('未能从 PDF 中提取到可读内容')

    return {
        'title': title,
        'author': author,
        'format': 'PDF',
        'cover': cover_file,
        'pageCount': page_count,
        'bodySize': body_size,
        'defaultViewMode': default_view_mode,
        'chapters': chapters,
        'outline': pdf_outline,
    }


def parse_book(file_path: str, book_id: str, covers_dir: str, default_title: str = ''):
    ext = os.path.splitext(file_path)[1].lower()
    if ext == '.epub':
        return parse_epub(file_path, book_id, covers_dir, default_title=default_title)
    if ext == '.txt':
        return parse_txt(file_path, default_title=default_title)
    if ext in ('.md', '.markdown'):
        return parse_md(file_path, default_title=default_title)
    if ext == '.pdf':
        return parse_pdf(file_path, book_id, covers_dir, default_title=default_title)
    raise ValueError(f'暂不支持的文件格式：{ext}')
