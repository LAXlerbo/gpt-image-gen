"""SubNest 图片请求与素材处理。"""
import io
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


def build_image_params(args, model, fmt, is_edit=False):
    prompt = (args.prompt or '').strip()
    style = (getattr(args, 'style', None) or '').strip()
    if style:
        prompt += '\n\nStyle: ' + style
    params = {'model': model, 'prompt': prompt, 'n': args.n, 'size': args.size,
              'output_format': fmt}
    if args.response_format != 'auto':
        params['response_format'] = args.response_format
    if fmt == 'gif':
        params['frame_count'] = args.num_frames or 9
        params['frame_duration_ms'] = args.frame_duration or 200
    if fmt == 'svg' and args.svg_model:
        params['svg'] = {'model': args.svg_model}
    for name in ('quality', 'background', 'complexity'):
        if getattr(args, name, None):
            params[name] = getattr(args, name)
    return params


def build_multipart(fields, files):
    boundary = '----WbImageGen' + secrets.token_hex(8)
    chunks = []
    for name, value in fields:
        chunks.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                       % (boundary, name, value)).encode('utf-8'))
    for name, filename, mime, data in files:
        safe_name = re.sub(r'["\\\r\n]+', '_', str(filename or 'file'))
        chunks.append(('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                       'Content-Type: %s\r\n\r\n' % (boundary, name, safe_name, mime)).encode('utf-8'))
        chunks.extend([data, b'\r\n'])
    chunks.append(('--%s--\r\n' % boundary).encode('utf-8'))
    return b''.join(chunks), 'multipart/form-data; boundary=' + boundary
