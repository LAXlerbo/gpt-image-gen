"""SubNest 原文件交付与本地补领。"""
import base64
import hashlib
import http.client
import io
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import tempfile
import time
from urllib.parse import unquote_to_bytes, urljoin, urlsplit
import xml.etree.ElementTree as ET

from wire import HOST, LIMIT, Stop

FORMATS = ('png', 'jpeg', 'webp', 'gif', 'svg')
TTL = 86400
STORE = Path.home() / '.native-gpt-image'


def check_svg(raw):
    if len(raw) > 8 * 1024 * 1024 or b'\x00' in raw:
        raise Stop('SVG 超过大小限制或编码不符。')
    text = raw.decode('utf-8-sig').lstrip()
    text = re.sub(r'^<\?xml\s+[^?]*\?>', '', text, count=1)
    if re.search(r'<!\s*(DOCTYPE|ENTITY)|<\?', text, re.I):
        raise Stop('SVG 含不受支持的外部声明。')
    root = ET.fromstring(text)
    ns = '{http://www.w3.org/2000/svg}'
    if root.tag not in ('svg', ns + 'svg'):
        raise Stop('服务返回的不是 SVG 文件。')
    allowed = set(('svg g defs symbol use title desc metadata path rect circle ellipse line polyline polygon '
                   'text textPath tspan linearGradient radialGradient stop pattern clipPath mask marker '
                   'filter feGaussianBlur feBlend feOffset feColorMatrix feFlood feComposite feMerge '
                   'feMergeNode feDropShadow feTurbulence feDisplacementMap feMorphology style').split())
    def local_style(value):
        value = re.sub(r'''url\(\s*['"]?#[\w.:-]+['"]?\s*\)''', '', value, flags=re.I)
        if re.search(r'url\s*\(|@|\\|/\*|expression\s*\(|(?:https?|file|data|javascript):', value, re.I):
            raise Stop('SVG 包含外部资源或动态样式。')
    for i, node in enumerate(root.iter()):
        name = node.tag.removeprefix(ns)
        if i > 100000 or name not in allowed:
            raise Stop('SVG 含不受支持的元素或内容过多。')
        if name == 'style':
            local_style(''.join(node.itertext()))
        for attr, value in node.attrib.items():
            key = attr.split('}')[-1].lower()
            if key.startswith('on') or key in ('src', 'base'):
                raise Stop('SVG 含活动内容。')
            if key == 'href' and not re.fullmatch(r'#[\w.:-]+', value):
                raise Stop('SVG 只能引用文件内部的元素。')
            local_style(value)
    return {'format': 'svg'}


def inspect_file(raw, expected):
    if not raw or len(raw) > LIMIT:
        raise Stop('文件为空或超过 32 MiB。')
    stripped = raw.removeprefix(b'\xef\xbb\xbf').lstrip()
    if stripped.startswith(b'<'):
        return check_svg(raw)
    from PIL import Image
    with Image.open(io.BytesIO(raw), formats=['PNG', 'JPEG', 'WEBP', 'GIF']) as im:
        actual = im.format.lower()
        if im.width * im.height > 32000000:
            raise Stop('图片尺寸超过限制。')
        info = {'format': actual, 'pixels': list(im.size)}
        if actual == 'gif':
            if not raw.endswith(b';'):
                raise Stop('GIF 文件不完整。')
            delays = []
            loop = im.info.get('loop')
            for i in range(17):
                try:
                    im.seek(i)
                except EOFError:
                    break
                if i >= 16 or im.width * im.height * (i + 1) > 140000000:
                    raise Stop('GIF 帧数或总像素数超过限制。')
                im.load()
                delays.append(im.info.get('duration'))
            info.update(frames=len(delays), delays_ms=delays, loop=loop, animated=len(delays)>1)
        else:
            im.load()
    return info


def destination(directory, prefix, fmt):
    if not directory.is_dir() or fmt not in FORMATS or not re.fullmatch(r'[\w-][\w.-]{0,99}',prefix):
        raise Stop('请指定已有目录和简短的文件名前缀。')
    path = directory.resolve() / (prefix + '.' + fmt)
    if path.exists() or path.is_symlink():
        raise Stop('文件已存在，请更换文件名前缀。')
    return path


def deliver(raw, dst):
    info = inspect_file(raw, dst.suffix[1:])
    if info['format'] != dst.suffix[1:]:
        dst = dst.with_suffix('.'+info['format'])
        if dst.exists() or dst.is_symlink():
            dst = dst.with_name(dst.stem+'-'+secrets.token_hex(4)+dst.suffix)
    fd, name = tempfile.mkstemp(dir=dst.parent, prefix='.native-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if hashlib.sha256(Path(name).read_bytes()).digest() != hashlib.sha256(raw).digest():
            raise Stop('文件写入校验未通过。')
        if os.name == 'nt':
            if dst.exists():
                raise Stop('目标文件已存在。')
            os.replace(name, dst)
        else:
            os.link(name, dst)
    finally:
        Path(name).unlink(missing_ok=True)
    return {'file': str(dst), **info}


def parse_url(value):
    if (not isinstance(value, str) or not value.isascii() or len(value)>16384 or
            re.search(r'[\x00-\x20\x7f\\#]', value) or value.startswith('//')):
        raise Stop('无法使用返回的图片链接。')
    if value.startswith('/'):
        value = 'https://' + HOST + value
    u = urlsplit(value)
    host = u.hostname or ''
    if (u.scheme != 'https' or u.netloc.lower() not in (host, host+':443') or
            len(host)>253 or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}',host)
            or not u.path.startswith('/') or u.path.startswith('//')):
        raise Stop('只接受 HTTPS 图片地址。')
    return host, u.path + ('?' + u.query if u.query else '')


class ImageConnection(http.client.HTTPSConnection):
    def connect(self):
        candidates = socket.getaddrinfo(self.host,443,type=socket.SOCK_STREAM)
        for family,kind,proto,_,addr in candidates:
            ip = ipaddress.ip_address(addr[0])
            if not ip.is_global or ip.is_multicast or getattr(ip,'ipv4_mapped',None):
                raise Stop('图片域名未解析到允许的公网地址。')
        for family,kind,proto,_,addr in candidates:
            if family not in (socket.AF_INET,socket.AF_INET6):
                continue
            sock = socket.socket(family,kind,proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(addr)
            except OSError:
                sock.close()
                continue
            try:
                self.sock = self._context.wrap_socket(sock,server_hostname=self.host)
            except Exception:
                sock.close()
                raise
            return
        raise Stop('图片站点暂时无法连接。')


def download(url, save_redirect):
    visited = set()
    for _ in range(4):
        if url in visited:
            raise Stop('图片地址重复跳转，已停止。')
        visited.add(url)
        host,path = parse_url(url)
        conn = ImageConnection(host,timeout=45,context=ssl.create_default_context())
        try:
            conn.request('GET',path,headers={'Accept':'image/*, application/octet-stream'})
            response = conn.getresponse()
            if response.status in (301,302,303,307,308):
                location = response.getheader('Location')
                if not location:
                    raise Stop('图片跳转地址为空。')
                url = urljoin('https://'+host+path,location)
                parse_url(url)
                save_redirect(url)
                continue
            if response.status != 200:
                raise Stop(f'下载失败（{response.status}），请检查链接是否过期。')
            if response.length is not None and response.length > LIMIT:
                raise Stop('图片超过 32 MiB。')
            length = response.length
            data = response.read(LIMIT+1)
            if length is not None and len(data)!=length:
                raise Stop('下载不完整，请补领。')
            return data
        finally:
            conn.close()
    raise Stop('图片跳转次数超限。')


class Receipts:
    def __init__(self):
        if not STORE.exists():
            STORE.mkdir(mode=0o700)
        dbfile = STORE/'receipts.db'
        if STORE.is_symlink() or dbfile.is_symlink() or not STORE.is_dir():
            raise Stop('补领目录不可用。')
        if os.name == 'posix' and (STORE.stat().st_uid != os.getuid() or STORE.stat().st_mode & 0o077):
            raise Stop('请限制补领目录权限为当前用户。')
        self.db = sqlite3.connect(dbfile,timeout=5)
        self.db.execute('PRAGMA secure_delete=ON')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, target TEXT, created INTEGER, model TEXT, fmt TEXT, rid TEXT, url TEXT, digest TEXT, frames INTEGER, state TEXT, tries INTEGER DEFAULT 0)')
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(orders)')}
            if 'requested_size' not in columns:
                self.db.execute('ALTER TABLE orders ADD COLUMN requested_size TEXT')
            if 'delay_ms' not in columns:
                self.db.execute('ALTER TABLE orders ADD COLUMN delay_ms INTEGER')
            self.db.execute('DELETE FROM orders WHERE created<=?',(int(time.time())-TTL,))
            # v1.1.0 used delivered for both delivery and checked closure. Snapshot
            # only pre-upgrade candidates; never infer failure from a missing file.
            if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_receipts'").fetchone():
                self.db.execute('CREATE TABLE legacy_receipts (id TEXT PRIMARY KEY, created INTEGER NOT NULL)')
                self.db.execute("INSERT INTO legacy_receipts SELECT id,created FROM orders WHERE state='delivered'")
            self.db.execute('DELETE FROM legacy_receipts WHERE created<=?', (int(time.time())-TTL,))

    def confirmation(self, dst, digest):
        """Bind a retry to the last checked closure, never to a successful delivery."""
        path = os.fsencode(dst)
        target = hashlib.sha256(path).hexdigest()
        previous = self.db.execute(
            'SELECT id,state FROM orders WHERE target=? AND digest=? ORDER BY rowid DESC LIMIT 1',
            (target, digest)).fetchone()
        material = digest.encode() + path
        if previous:
            if previous[1] != 'closed_checked':
                raise Stop('同一请求已提交。请核对交付结果、pending 和使用记录，不重复提交。')
            material += b'\x00checked-retry:' + previous[0].encode()
        return hashlib.sha256(material).hexdigest()[:16]

    def begin(self,dst,model,digest,frames,confirmation,*,size=None,delay_ms=None):
        tag=confirmation
        target=hashlib.sha256(os.fsencode(dst)).hexdigest()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if tag != self.confirmation(dst, digest):
                raise Stop('请求状态已变化，请重新预览并确认。')
            if self.db.execute("SELECT 1 FROM orders WHERE id=? OR (state NOT IN ('delivered','different_result','closed_checked','closed_result') AND (target=? OR digest=?))",(tag,target,digest)).fetchone():
                raise Stop('本次确认已使用或存在同内容未结任务。请核对 pending 和使用记录，不重复提交。')
            self.db.execute("""INSERT INTO orders
                (id,target,created,model,fmt,rid,url,digest,frames,state,tries,requested_size,delay_ms)
                VALUES(?,?,?,?,?,'','',?,?,'sending',0,?,?)""",
                (tag,target,int(time.time()),model,dst.suffix[1:],digest,frames,size,delay_ms))
        return tag

    def attach(self,tag,url):
        parse_url(url)
        with self.db:
            self.db.execute('UPDATE orders SET url=? WHERE id=?',(url,tag))

    def identify(self,tag,rid):
        if rid and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,100}',rid) and not rid.lower().startswith('sk-'):
            with self.db:
                self.db.execute('UPDATE orders SET rid=? WHERE id=?',(rid,tag))

    def pending(self):
        rows=self.db.execute("SELECT id,created,model,fmt,rid,url,state,tries FROM orders WHERE state NOT IN ('delivered','closed_checked','closed_result') ORDER BY created DESC")
        return [dict(receipt=i, time=time.strftime('%Y-%m-%d %H:%M:%S %z',time.localtime(t)),model=m,format=f,request_id=r or None,host=parse_url(u)[0] if u else None,state=s,can_fetch=s=='ready' and bool(u) and n<2) for i,t,m,f,r,u,s,n in rows]

    def get(self,tag):
        row=self.db.execute('SELECT fmt,url FROM orders WHERE id=?',(tag,)).fetchone()
        if not row or not row[1]:
            raise Stop('未找到可补领的链接，请在使用记录中核对该笔消费。')
        return row

    def expected(self,tag):
        return self.db.execute('SELECT frames,requested_size,delay_ms FROM orders WHERE id=?',(tag,)).fetchone()

    def pause(self,tag,exc):
        with self.db:
            self.db.execute("UPDATE orders SET state=CASE WHEN url!='' AND tries<2 THEN 'ready' ELSE ? END WHERE id=?",(getattr(exc,'state','check_usage'),tag))

    def claim(self,tag):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not self.db.execute("UPDATE orders SET state='fetching',tries=tries+1 WHERE id=? AND state='ready' AND tries<2",(tag,)).rowcount:
                raise Stop('不可重复补领，请查看使用记录。')

    def finish(self,tag,status):
        with self.db:
            self.db.execute("UPDATE orders SET state=?,url='' WHERE id=?",(status,tag))

    def resolve(self, tag, *, legacy_failed=False):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if legacy_failed:
                # Require an explicit per-receipt attestation for ambiguous v1.1.0 rows.
                changed = self.db.execute("""
                    UPDATE orders SET state='closed_checked', url=''
                    WHERE id=? AND state='delivered' AND EXISTS (
                        SELECT 1 FROM legacy_receipts l
                        WHERE l.id=orders.id AND l.created=orders.created)
                """, (tag,)).rowcount
            else:
                changed = self.db.execute("""
                    UPDATE orders SET state=CASE WHEN state='different_result'
                        THEN 'closed_result' ELSE 'closed_checked' END, url=''
                    WHERE id=? AND state NOT IN ('sending','fetching','delivered',
                        'closed_checked','closed_result')
                """, (tag,)).rowcount
            if not changed:
                raise Stop('任务不存在、已关闭、仍在处理中或不符合旧版失败回执条件。')


def unpack(row,receipts,tag):
    url=row.get('url') or ''
    inline=row.get('b64_json') or row.get('svg') or ''
    if isinstance(url,str) and url.startswith('data:'):
        inline=inline or url
    elif url:
        try:
            receipts.attach(tag,url)
        except (ValueError, Stop):
            if not inline:
                raise
    if inline:
        if not isinstance(inline,str):
            raise Stop('内嵌图片格式有误。')
        if inline.lstrip().startswith('<'):
            return inline.encode('utf-8')
        if inline.startswith('data:'):
            header,_,inline=inline.partition(',')
            if not re.fullmatch(r'data:image/(?:png|jpeg|webp|gif|svg\+xml)(?:;charset=utf-8)?(?:;base64)?',header,re.I):
                raise Stop('无法识别内嵌图片格式。')
            if not header.lower().endswith(';base64'):
                return unquote_to_bytes(inline)
        return base64.b64decode(''.join(inline.split()),validate=True)
    _,url=receipts.get(tag)
    return download(url,lambda new:receipts.attach(tag,new))
