"""SubNest 图片请求与素材处理。"""
import io
import math
import os
import re
import secrets
import subprocess
import sys
import warnings

HOST = 'api.subnest.top'
SERVICE = 'top.subnest.api.workbuddy-image'
LIMIT = 32 * 1024 * 1024


class Stop(Exception):
    pass


def restrict_umask():
    """限制新建文件权限；Windows 无 umask，跳过。"""
    if os.name == 'posix' and hasattr(os, 'umask'):
        os.umask(0o077)


def key():
    token = os.getenv('SUBNEST_IMAGE_API_KEY', '').strip()
    if not token and sys.platform == 'darwin':
        r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', SERVICE,
                            '-a', 'subnest-image', '-w'], capture_output=True, timeout=60)
        if r.returncode == 0:
            token = r.stdout.decode('ascii', errors='ignore').strip()
    if not token and os.name == 'nt':
        try:
            import win32cred
            creds = win32cred.CredRead(TypeName='generic', TargetName=SERVICE,
                                       CredFlags=win32cred.CRED_FLAGS.FAST)
            token = creds.get('CredentialBlob', b'').decode('utf-16', errors='ignore').strip()
        except Exception:
            pass
    if not re.fullmatch('[!-~]{8,1024}', token):
        raise Stop('未获得 Subnest 生图专用授权。请运行技能的 setup 脚本完成配置，或设置环境变量 SUBNEST_IMAGE_API_KEY。')
    return token


def raster(data):
    from PIL import Image, ImageOps
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=['PNG', 'JPEG', 'WEBP']) as im:
            if im.width * im.height > 32_000_000 or getattr(im, 'is_animated', False):
                raise Stop('仅支持 3200 万像素以内的静态图片。')
            im.load()
            clean = ImageOps.exif_transpose(im).convert('RGBA' if im.has_transparency_data else 'RGB')
            clean.info.clear()
            buf = io.BytesIO()
            clean.save(buf, 'PNG')
            return buf.getvalue(), clean.size


# Reference canvases guide automatic sizing; they are not an API allowlist.
TIER_CANVASES = {'1K': (1024, 1024), '2K': (2048, 2048), '4K': (3840, 2160)}
PIXELS = r'([1-9]\d{0,4})\s*[xX×*]\s*([1-9]\d{0,4})'


def image_size(value):
    if isinstance(value, str):
        value = value.strip().upper()
        if value in TIER_CANVASES or value == 'AUTO':
            return value
        pair = re.fullmatch(PIXELS, value)
        if pair:
            return 'x'.join(pair.groups())
    raise Stop('请指定正整数宽×高、1K/2K/4K 档位或 auto。')


def size_spec(args):
    choices = {image_size(getattr(args, key)) for key in ('size', 'resolution', 'image_size')
               if getattr(args, key, None) is not None}
    if 'AUTO' in choices:
        if len(choices) != 1:
            raise Stop('auto 不能与指定档位或尺寸混用。')
        return 'auto', None
    tiers = choices.intersection(TIER_CANVASES)
    exact = choices - tiers
    if len(tiers) > 1 or len(exact) > 1:
        raise Stop('size、resolution 和 image_size 指定的尺寸不一致。')
    tier, pixels = next(iter(tiers), None), next(iter(exact), None)
    if tier and pixels and math.prod(map(int, pixels.split('x'))) > math.prod(TIER_CANVASES[tier]):
        raise Stop('指定像素超出本地选档预算，请只提供精确宽高或调整档位。')
    return pixels, tier


def gif_timing(args):
    count = 9 if args.num_frames is None else args.num_frames
    delay = 200 if args.frame_duration is None else args.frame_duration
    if type(count) is not int or not 2 <= count <= 16 or type(delay) is not int or not 20 <= delay <= 2000:
        raise Stop('GIF 需 2–16 帧，单帧时长为 20–2000 毫秒。')
    return count, ((delay + 5) // 10) * 10


def aligned_size(shape, budget, minimum):
    # Search the 16 px grid, favoring exact ratios near the target area.
    w, h = shape
    if max(w,h) > 3*min(w,h):
        raise Stop('请将宽高比控制在 1:3 至 3:1 之间。')
    best = None
    for x in range(16, 3841, 16):
        low = max(16, ((minimum + x*16-1)//(x*16))*16, ((x+47)//48)*16)
        high = min(3840, 3*x, budget//(x*16)*16)
        if low > high:
            continue
        y = min(high, max(low, round(x*h/(w*16))*16))
        area = x*y
        error = abs(math.log(x*h/(y*w)))
        rank = (x*h != y*w, error + .08*(1-area/budget), -area)
        if best is None or rank < best[0]:
            best = rank, f'{x}x{y}'
    if not best:
        raise Stop('像素预算不足，请放宽预算或减少帧数。')
    return best[1]


def choose_size(args, reference=None):
    pixels, tier = size_spec(args)
    if pixels:
        return pixels
    text = args.prompt or ''
    # Ignore input dimensions and negated examples when inferring output size.
    text = re.sub(r'(?:原图|参考图|输入|不要|避免|不是|source|input)\s*(?:尺寸|分辨率)?\s*(?:为|是|[:：])?\s*' + PIXELS, '', text, flags=re.I)
    matches = re.findall(r'(?<!\d)' + PIXELS + r'(?!\d)', text)
    explicit = {f'{w}x{h}' for w,h in matches if len(w)>=2 and len(h)>=2}
    if len(explicit)>1:
        raise Stop('描述里有多个画布尺寸，请明确输出宽高。')
    if explicit:
        return explicit.pop()
    requested = re.search(r'(?<![\da-z])([124])k(?![\da-z])', text, re.I)
    if not tier and requested:
        tier = requested[1] + 'K'
    ratio = re.search(r'(?<![\d:：])([1-9]\d{0,3})\s*[:：]\s*([1-9]\d{0,3})(?![\d:：])', text)
    if ratio:
        shape = tuple(map(int,ratio.groups()))
    elif re.search(r'保留原图比例|保持原比例|原画幅|原图比例|原始比例', text) and reference:
        shape = reference
    elif re.search(r'正方形|方形头像|方图|方版|square', text, re.I):
        shape = (1,1)
    elif re.search(r'竖屏|手机壁纸|手机锁屏|phone wallpaper', text, re.I):
        shape = (9,16)
    elif re.search(r'横屏|桌面壁纸|电脑壁纸|视频封面|幻灯片|宽屏|banner|\bppt\b', text, re.I):
        shape = (16,9)
    elif re.search(r'横版|横向|横图|landscape format', text, re.I):
        shape = reference if reference and reference[0]>reference[1] else (4,3)
    elif re.search(r'竖版|竖向|竖图|portrait format', text, re.I):
        shape = reference if reference and reference[1]>reference[0] else (3,4)
    elif re.search(r'头像|图标|贴纸|avatar|icon', text, re.I):
        shape = (1,1)
    elif reference:
        shape = reference
    elif re.search(r'海报|书封|poster', text, re.I):
        shape = (3,4)
    elif re.search(r'绘本|连环画|picture book', text, re.I):
        shape = (4,3)
    else:
        shape = TIER_CANVASES[tier or '1K']
    if not tier and reference and shape == reference and re.search(r'原尺寸|原图大小|原始分辨率|原分辨率',text):
        return f'{shape[0]}x{shape[1]}'
    gif = args.format == 'gif'
    limit = getattr(args, 'gif_max_pixels', None)
    if gif and not (tier or ratio or limit or re.search(r'保持原比例|保留原图比例|原画幅|原图比例|原始比例|竖屏|横屏|横版|竖版|方形|方图|square|portrait format|landscape format', text, re.I)):
        return 'auto'
    budget = math.prod(TIER_CANVASES[tier or '1K'])
    if gif and limit:
        budget = min(budget, limit // (gif_timing(args)[0] * args.n))
    return aligned_size(shape, budget, 256 if gif else 655360)


def check_size(size, fmt, count, limit):
    if size == 'auto':
        if limit is not None:
            raise Stop('服务端 auto 无法预先保证像素预算，请省略 --size 让本地推算或指定宽高。')
        return
    w, h = map(int, size.split('x'))
    if min(w,h) <= 0 or w % 16 or h % 16:
        raise Stop(f'{size} 的宽高需为 16 的正整数倍，请明确新尺寸或使用 auto。')
    if max(w,h)>3840 or max(w,h)>3*min(w,h) or w*h>8294400 or (fmt!='gif' and w*h<655360):
        raise Stop(f'{size} 超出客户端画幅范围：最长边 3840，比例 1:3 至 3:1，单帧最多 8294400 像素，静态图至少 655360 像素。')
    if limit is not None and w*h*count > limit:
        raise Stop(f'整段动图共 {w*h*count} 像素，超出指定预算 {limit}。请减小尺寸或帧数。')


def build_image_params(args, model, fmt, is_edit=False, reference=None, *, channel='subnest'):
    # Validation profile only; never changes the configured host.
    ceiling = {'openai': 10, 'subnest': 128}.get(channel)
    if ceiling is None or type(args.n) is not int or not 1 <= args.n <= ceiling:
        raise Stop('请检查渠道和图片数量 n（OpenAI 1–10，SubNest 1–128）。')
    limit = getattr(args, 'gif_max_pixels', None)
    if limit is not None and (fmt != 'gif' or type(limit) is not int or limit <= 0):
        raise Stop('整段像素预算仅适用于 GIF，需指定正整数。')
    if fmt == 'gif':
        frames, delay = gif_timing(args)
    size = choose_size(args, reference)
    check_size(size, fmt, args.n * frames if fmt == 'gif' else args.n, limit)
    prompt = (args.prompt or '').strip()
    style = (getattr(args, 'style', None) or '').strip()
    if style:
        prompt += '\n\nStyle: ' + style
    params = {'model': model, 'prompt': prompt, 'n': args.n, 'size': size,
              'output_format': fmt}
    if args.response_format != 'auto':
        params['response_format'] = args.response_format
    if fmt == 'gif':
        params['frame_count'] = frames
        params['frame_duration_ms'] = delay
    if fmt == 'svg' and args.svg_model:
        raise Stop('当前接口不支持嵌套的 svg.model 设置，请移除 --svg-model 或使用独立的 SVG 生成入口。')
    for name in ('quality', 'background', 'complexity'):
        if getattr(args, name, None):
            params[name] = getattr(args, name)
    if any(type(v) not in (str, int) for v in params.values()):
        raise Stop('图片请求不支持嵌套设置。')
    return params


def build_multipart(fields, files):
    boundary = '----WbImageGen' + secrets.token_hex(8)
    chunks = []
    seen = set()
    for name, value in fields:
        if name in seen or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) or type(value) not in (str, int):
            raise Stop('表单设置不能重复或嵌套。')
        seen.add(name)
        chunks.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                       % (boundary, name, value)).encode('utf-8'))
    for name, filename, mime, data in files:
        safe_name = re.sub(r'["\\\r\n]+', '_', str(filename or 'file'))
        chunks.append(('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                       'Content-Type: %s\r\n\r\n' % (boundary, name, safe_name, mime)).encode('utf-8'))
        chunks.extend([data, b'\r\n'])
    chunks.append(('--%s--\r\n' % boundary).encode('utf-8'))
    return b''.join(chunks), 'multipart/form-data; boundary=' + boundary
