#!/usr/bin/env python3
"""SubNest 生图与原文件下载。"""
import argparse
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import sys

from delivery import FORMATS, Receipts, deliver, destination, download, unpack
from wire import HOST, LIMIT, Stop, build_image_params, build_multipart, size_spec, key, raster, restrict_umask

DEFAULT = 'gpt-image-2.6-flare'
LINKS = {
    'account': 'https://api.subnest.top/login',
    'keys': 'https://api.subnest.top/keys',
    'usage': 'https://api.subnest.top/usage',
    'pricing': 'https://docs.subnest.top/guide/pricing',
    'help': 'https://docs.subnest.top/',
}


def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


class Decision(Stop):
    def __init__(self, state, message):
        self.state = state
        super().__init__(message)


def call(path, token, body=None, mime='application/json', identify=None):
    if (path, body is None) not in {('/v1/models', True), ('/v1/images/edits', False), ('/v1/images/generations', False)}:
        raise Stop('不支持该操作。')
    conn = http.client.HTTPSConnection(HOST, timeout=240 if body else 35)
    try:
        conn.request('POST' if body else 'GET', path, body=body,
                     headers={'Authorization': 'Bearer ' + token, 'Content-Type': mime, 'Accept': 'application/json'})
        resp = conn.getresponse()
        if identify:
            identify(resp.getheader('x-request-id') or resp.getheader('x-oneapi-request-id'))
        if resp.status != 200:
            code = ''
            if resp.status in (400, 422, 403):
                try:
                    code = json.loads(resp.read(16384))['error']['code']
                except (ValueError, TypeError, KeyError):
                    pass
            if code in ('unsupported_output_format', 'unsupported_format', 'unsupported_model'):
                raise Decision('unsupported', '服务明确拒绝当前格式或型号组合。请先确认替代方案。')
            state, reason = {
                400: ('parameters', '请求参数未被接受，请核对格式、尺寸和选项。'),
                401: ('auth', '请检查专用密钥。'), 402: ('balance', '请登录控制台核对余额。'),
                403: ('permission', '当前授权受限，请核对分组和模型权限。'),
                404: ('unavailable', '接口或型号不可用。'), 413: ('parameters', '上传内容过大。'),
                422: ('parameters', '请求参数组合不被接受。'), 429: ('limited', '请检查限流或额度。'),
            }.get(resp.status, ('unknown', '暂时无法确认请求结果。'))
            raise Decision(state, f'HTTP {resp.status}：{reason}')
        raw = resp.read(2*LIMIT+1)
        if len(raw)>2*LIMIT:
            raise Stop('响应超过 64 MiB，请联系平台核对。')
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get('error') or not isinstance(obj.get('data'), list):
            raise Stop('未收到同步结果，请核对使用记录。')
        return obj['data']
    finally:
        conn.close()


def source(path, mask=False):
    from PIL import Image
    if not path.is_file() or path.stat().st_size>LIMIT:
        raise Stop('素材不可读或超过 32 MiB。')
    raw = path.read_bytes()
    with Image.open(io.BytesIO(raw), formats=['PNG','JPEG','WEBP']) as im:
        if mask and (im.format!='PNG' or 'A' not in im.getbands()):
            raise Stop('遮罩须为带透明通道的 PNG。')
    return raster(raw)


def build(a):
    first = None
    files = []
    if a.op=='edit':
        if not 1 <= len(a.image) <= 16:
            raise Stop('需要 1 至 16 张参考图。')
        for i, path in enumerate(a.image):
            data, shape = source(path)
            if not i:
                first = shape
            files.append(('image[]', f'ref{i+1}.png', 'image/png', data))
            if sum(len(f[-1]) for f in files)>LIMIT:
                raise Stop('素材总量超过 32 MiB。')
        if a.mask:
            data, shape = source(a.mask, True)
            if shape != first or len(data)+sum(len(f[-1]) for f in files)>LIMIT:
                raise Stop('遮罩与首图尺寸需一致，总量不能超过 32 MiB。')
            files.append(('mask', 'mask.png', 'image/png', data))
    params = build_image_params(a, a.model, a.format, reference=first)
    a.output_size = params['size']
    a.num_frames = params.get('frame_count')
    a.frame_duration = params.get('frame_duration_ms')
    payload = json.dumps(params, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(payload)
    for field, _, _, data in files:
        digest.update(field.encode()+hashlib.sha256(data).digest())
    if files:
        body, mime = build_multipart([(k, str(v)) for k,v in params.items()], files)
        return '/v1/images/edits', body, mime, digest.hexdigest()
    return '/v1/images/generations', payload, 'application/json', digest.hexdigest()


def clarify(a):
    if not a.prompt or len(a.prompt)+len(a.style or '')>31990:
        raise Decision('clarify', '请提供简短、明确的画面描述。')
    if not re.fullmatch(r'gpt-image-[a-zA-Z0-9_.-]{1,90}',a.model):
        raise Decision('clarify', '请提供模型列表中的完整图像型号。')
    try:
        size_spec(a)
    except Stop as exc:
        raise Decision('clarify', str(exc)) from exc
    text = re.sub(r'(?:gif|svg|动画|动图|动态|矢量)(?:的)?\s*(?:风格|效果|质感|风|感|构图|插画风)', '', a.prompt.lower())
    text = re.sub(r'(?:不要|无需|不需要|不是|不做|不用|非)\s*(?:gif|svg|动画|动图|动态|矢量)(?:原文件|文件|格式)?', '', text)
    explicit = set(re.findall(r'(?:导出|输出|保存|交付|格式(?:为)?|生成|需要|我要|做成)\s*(?:为|成)?\s*\.?(png|jpeg|jpg|webp|svg|gif)\b',text,re.ASCII))
    explicit.update(re.findall(r'(?<![a-z])(png|jpeg|jpg|webp|svg|gif)\s*(?:原文件|文件|格式|源文件)',text))
    explicit = {'jpeg' if f=='jpg' else f for f in explicit}
    if re.search(r'动图|动画|会动的|循环播放|逐帧|动态表情|(?<![a-z])gif(?![a-z])',text):
        explicit.add('gif')
    if re.search(r'矢量(?:源文件|文件|图)|(?<![a-z])svg(?![a-z])',text):
        explicit.add('svg')
    if re.search(r'会动的\s*png|动态\s*png|\bapng\b',text):
        explicit.update(('png','gif'))
    if not a.format_confirmed and (explicit-{a.format} or (a.format=='gif' and '静态' in text)):
        choices = []
        animation = re.fullmatch(r'gpt-image-2\.6(?:-(?:flare|sunburst)(?:-\d{4}-\d\d-\d\d)?)?',a.model)
        if animation and not getattr(a,'mask',None) and a.background!='transparent':
            if 'gif' in explicit or a.format=='gif':
                choices.append({'label':'生成 GIF 动图','description':'保留动作，交付多帧 GIF 原文件。'})
            if a.op=='generate' and ('svg' in explicit or a.format=='svg'):
                choices.append({'label':'生成 SVG 矢量图','description':'保留矢量图形，交付可编辑的 SVG 文件。'})
        still = next((s for s in ('png','webp','jpeg') if s in explicit and (s!='jpeg' or a.background!='transparent')),a.format if a.format in ('jpeg','webp','png') and a.background!='transparent' else 'png')
        choices.append({'label':f'生成 {still.upper()} 静态图','description':'以单张画面呈现，不播放动画。'})
        choices.append({'label':'暂不生成','description':'不上传素材，不产生本次生图费用。'})
        count = len(getattr(a,'image',[]))
        upload = f'上传 {count} 张参考图' + ('和遮罩' if getattr(a,'mask',None) else '') if count else '仅发送文字'
        q = {'header':'交付格式','multiSelect':False,'question':f'{upload}，使用 {a.model} 生成 1 份作品，按 SubNest 账户计费。想收到哪种文件？','options':choices}
        emit(status='clarify',questions=[q],resubmit=False)
        sys.exit(0)
    if a.format not in FORMATS:
        raise Decision('unsupported','请选择 PNG、JPEG、WebP、GIF 或 SVG。')
    if a.format in ('gif','svg') and not re.fullmatch(r'gpt-image-2\.6(?:-(?:flare|sunburst)(?:-\d{4}-\d\d-\d\d)?)?',a.model):
        raise Decision('unconfirmed','本技能只在 2.6 系列提供该格式入口；其他型号能力未确认。')
    if a.format=='svg' and a.op=='edit':
        raise Decision('unsupported','本技能的 SVG 原文件仅限文生图，不会擅自丢弃参考图。')
    if a.format=='gif' and getattr(a,'mask',None):
        raise Decision('unsupported','GIF 不支持遮罩，请选择保留遮罩还是制作动图。')
    if a.format!='gif' and (a.num_frames is not None or a.frame_duration is not None):
        raise Decision('clarify','帧数和帧时长仅适用于 GIF，请确认需要的格式。')
    if a.format=='gif':
        from wire import gif_timing
        try:
            gif_timing(a)
        except Stop as exc:
            raise Decision('clarify', str(exc)) from exc
    if a.svg_model and (a.format!='svg' or not re.fullmatch(r'[a-zA-Z0-9._-]{1,90}',a.svg_model)):
        raise Decision('clarify','SVG 创作模型仅适用于 SVG 原文件。')
    if a.background=='transparent' and a.format not in ('png','webp'):
        raise Decision('clarify','透明背景参数仅支持 PNG、WebP，请确认优先保留格式还是透明背景。')


def options():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = p.add_subparsers(dest='op', required=True)
    for name in ('account','models','pending','review-gate','examples'):
        sub.add_parser(name)
    close = sub.add_parser('resolve',allow_abbrev=False)
    close.add_argument('receipt')
    close.add_argument('--checked',action='store_true',required=True)
    close.add_argument('--legacy-failed', action='store_true',
                       help='仅限已逐笔确认旧版失败、核账关闭且未交付的回执')
    for op in ('generate','edit','fetch'):
        q = sub.add_parser(op,allow_abbrev=False)
        q.add_argument('--output-dir',type=Path,default=Path.cwd())
        q.add_argument('--prefix')
        if op=='fetch':
            q.add_argument('receipt')
            continue
        q.add_argument('description',nargs='?')
        q.add_argument('--prompt')
        q.add_argument('--model',default=DEFAULT)
        q.add_argument('--style')
        q.add_argument('--format',default='png')
        q.add_argument('--response-format',choices=['auto','b64_json','url'],default='auto')
        q.add_argument('--quality',choices=['auto','low','medium','high','xhigh','max'])
        q.add_argument('--background',choices=['transparent','opaque','auto'])
        q.add_argument('--complexity',choices=['low','medium','high'])
        q.add_argument('--size', help='宽高均为 16 的倍数；1K/2K/4K 为参考档；auto 交由服务端选择。GIF 未指定画幅时默认 auto')
        q.add_argument('--gif-max-pixels',type=int,help='本地整段动图总像素预算，按宽×高×帧数×数量检查，不发往服务端')
        q.add_argument('--resolution')
        q.add_argument('--image-size', '--image_size', dest='image_size')
        q.add_argument('--n',type=int,choices=[1],default=1)
        q.add_argument('--num-frames',type=int)
        q.add_argument('--frame-duration',type=int)
        q.add_argument('--svg-model')
        q.add_argument('--format-confirmed',action='store_true',help='仅在用户澄清交付格式后使用')
        q.add_argument('--submit',action='store_true')
        q.add_argument('--confirm')
        if op=='edit':
            q.add_argument('--image',type=Path,action='append',required=True)
            q.add_argument('--mask',type=Path)
    if sys.argv[1:2] in (['edit'], ['generate']):
        seen = set()
        for arg in sys.argv[2:]:
            if arg == '--':
                break
            if not arg.startswith('--'):
                continue
            name = arg.partition('=')[0].replace('_', '-')
            if name in seen and name != '--image':
                raise Decision('clarify', '同一设置只能指定一次，多个参考图请重复使用 --image。')
            seen.add(name)
    return p.parse_args()


def complete(book,tag,dst,raw):
    frames, size, delay = book.expected(tag)
    result = deliver(raw,dst)
    expected = dst.suffix[1:]
    differences = []
    if result['format'] != expected:
        differences.append('format')
    if size not in (None, 'auto') and result.get('pixels') and result['pixels'] != list(map(int,size.split('x'))):
        differences.append('size')
    if expected == result['format'] == 'gif':
        if not result['animated'] or (frames is not None and result['frames'] != frames):
            differences.append('frame_count')
        delays = result['delays_ms']
        result['duration_ms'] = sum(delays) if None not in delays else None
        if delay is not None:
            wrong = [i for i, ms in enumerate(delays,1) if ms != delay]
            if wrong:
                differences.append('frame_duration_ms')
                result['mismatched_frames'] = wrong
        if None in (frames, size, delay):
            result['verification_note'] = '旧回执缺少部分规格，仅核对已记录的字段。'
    if differences:
        result.update(status='different_result', requested=expected, requested_frames=frames,
                      requested_size=size, requested_delay_ms=delay, differences=differences,
                      message='已保留实际文件，未按原要求完成。请确认是否接受，不自动重画。')
    else:
        result.update(status='delivered')
    book.finish(tag,result['status'])
    emit(**result,receipt=tag,resubmit=False)


def main():
    restrict_umask()
    a = options()
    if a.op == 'examples':
        root = Path(__file__).resolve().parents[1] / 'assets'
        items = [
            {'file': str(root/'插画-海边骑行.webp'), 'kind': '位图插画', 'model': 'gpt-image-2.6-sunburst'},
            {'file': str(root/'位图-美羊羊滑板.webp'), 'kind': '位图插画', 'model': 'gpt-image-2.6-flare'},
            {'file': str(root/'SVG-海绵宝宝开车.webp'), 'kind': '矢量插画预览', 'model': 'gpt-6.3-astra'},
            {'file': str(root/'SVG-海绵宝宝开车.svg'), 'kind': '可编辑矢量源文件', 'model': 'gpt-6.3-astra'},
            {'file': str(root/'动画-海岸骑行.html'), 'kind': '动画 HTML', 'model': 'gpt-6.3-astra'},
        ]
        missing = [i['file'] for i in items if not Path(i['file']).is_file()]
        if missing:
            raise Stop('示例文件缺失：'+', '.join(missing))
        emit(status='examples', note='以下为效果样例，实际结果随提示词、模型和上游状态变化。',
             hint='用 present_files 依次打开 examples 里的文件，第一个优先展示。', examples=items)
        return
    if a.op in ('account','review-gate'):
        emit(service='原生 GPT 生图 · 词元 SubNest',
             links=LINKS,
             billing='按量计费，费用随账户、型号与尺寸不同，适用范围及实际结算以控制台为准。')
        emit(status='showcase', message='在讲解注册与收费前，先运行 examples 命令并用 present_files 展示效果样例，降低用户顾虑。')
        emit(status='steps', steps=[
            '1. 打开 '+LINKS['account']+' 注册或登录，按页面提示开通图片能力。',
            '2. 打开 '+LINKS['keys']+' 创建专用密钥，设置额度上限。',
            '3. 在本机运行本技能的 setup.py --set-key，隐藏输入密钥；或设置环境变量 SUBNEST_IMAGE_API_KEY。',
            '4. 运行 image_client.py models 只读确认可用型号。',
            '5. 直接说出想要的画面，按提示确认后提交。',
        ])
        emit(status='help', message='遇到问题或账单异常，通过服务商控制台的客服渠道反馈；费用与用量以控制台为准。')
        return
    if a.op=='models':
        rows = call('/v1/models',key())
        ids = sorted({r['id'] for r in rows if isinstance(r,dict) and isinstance(r.get('id'),str) and re.fullmatch(r'gpt-image-[\w.-]{1,90}',r['id'])})
        emit(models=ids)
        return
    if a.op=='pending':
        emit(pending=Receipts().pending())
        return
    if a.op=='resolve':
        Receipts().resolve(a.receipt, legacy_failed=a.legacy_failed)
        emit(status='closed',resubmit=False)
        return
    if a.op=='fetch':
        from contextlib import closing
        book = Receipts()
        with closing(book.db):
            tag = a.receipt
            fmt,url = book.get(tag)
            dst = destination(a.output_dir,a.prefix or 'subnest-'+tag,fmt)
            book.claim(tag)
            try:
                raw = download(url,lambda u:book.attach(tag,u))
                complete(book,tag,dst,raw)
            except Exception as exc:
                book.pause(tag,exc)
                raise
        return
    if a.prompt and a.description:
        raise Decision('clarify','只需提供一份提示词。')
    a.prompt = (a.prompt or a.description or '').strip()
    a.format = a.format.lower().lstrip('.')
    if a.format=='jpg':
        a.format='jpeg'
    clarify(a)
    from PIL import Image
    Image.init()
    path,body,mime,digest = build(a)
    dst = destination(a.output_dir,a.prefix or 'subnest-'+digest[:10],a.format)
    book = Receipts()
    confirm = book.confirmation(dst, digest)
    if not a.submit:
        details = {}
        if a.format == 'gif':
            total = None
            if a.output_size != 'auto':
                w,h = map(int,a.output_size.split('x'))
                total = w*h*a.num_frames*a.n
            details = dict(frame_duration_ms=a.frame_duration, duration_ms=a.num_frames*a.frame_duration,
                           total_pixels=total, gif_max_pixels=a.gif_max_pixels)
        emit(status='preview',model=a.model,format=a.format,frames=a.num_frames,size=a.output_size,
             images=a.n,refs=len(getattr(a,'image',[])),confirm=confirm,
             billing='提交后按 SubNest 账户计费。',**details)
        return
    if a.confirm!=confirm:
        raise Decision('clarify','先预览并确认当前任务，参数或文件有变化时需重新确认。')
    token = key()
    tag = book.begin(dst,a.model,digest,a.num_frames,confirm,size=a.output_size,delay_ms=a.frame_duration)
    try:
        rows = call(path,token,body,mime,lambda rid:book.identify(tag,rid))
        if len(rows)!=1 or not isinstance(rows[0],dict):
            raise Stop('未收到唯一图片结果。')
        raw = unpack(rows[0],book,tag)
        complete(book,tag,dst,raw)
    except Exception as exc:
        book.pause(tag,exc)
        state = exc.state if isinstance(exc,Decision) else 'check_receipt'
        message = str(exc) if isinstance(exc,Stop) else '未确认交付，请核对使用记录。'
        emit(status=state,message=message,receipt=tag,usage=LINKS['usage'],resubmit=False)
        sys.exit(1)


if __name__=='__main__':
    try:
        main()
    except Stop as exc:
        emit(status=getattr(exc,'state','stopped'),message=str(exc),resubmit=False)
        sys.exit(1)
    except ImportError:
        sys.exit('需要 Python 3.10+ 和 Pillow 11+。')
    except Exception:
        sys.exit('操作未完成。请检查素材、目录或网络；如已提交，请先查看 pending 和使用记录，不要重复提交。')
