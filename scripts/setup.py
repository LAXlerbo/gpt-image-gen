#!/usr/bin/env python3
"""跨平台环境与密钥配置引导。agent 可据此提示用户或直接执行非交互部分。"""
import argparse
import getpass
import os
from pathlib import Path
import subprocess
import sys

SERVICE = 'top.subnest.api.workbuddy-image'
ACCOUNT = 'subnest-image'
ENV_KEY = 'SUBNEST_IMAGE_API_KEY'


def emit(**data):
    import json
    print(json.dumps(data, ensure_ascii=False), flush=True)


def check_python():
    ok = sys.version_info >= (3, 10)
    emit(item='python', ok=ok, version='.'.join(map(str, sys.version_info[:3])),
         need='3.10+', help='升级到 Python 3.10 或更高版本。' if not ok else '')
    return ok


def check_pillow():
    try:
        import PIL
        ok = tuple(map(int, PIL.__version__.split('.')[:2])) >= (11, 0)
        emit(item='pillow', ok=ok, version=PIL.__version__, need='11+',
             help='执行 python -m pip install "Pillow>=11" 安装。' if not ok else '')
        return ok
    except ImportError:
        emit(item='pillow', ok=False, version=None, need='11+',
             help='执行 python -m pip install "Pillow>=11" 安装。')
        return False


def env_has_key():
    return bool(os.getenv(ENV_KEY, '').strip())


def macos_key():
    r = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', SERVICE,
                        '-a', ACCOUNT, '-w'], capture_output=True, timeout=60)
    return r.returncode == 0 and bool(r.stdout.strip())


def windows_key():
    try:
        import win32cred
        c = win32cred.CredRead(TypeName='generic', TargetName=SERVICE,
                               CredFlags=win32cred.CRED_FLAGS.FAST)
        return bool(c.get('CredentialBlob'))
    except Exception:
        return False


def save_macos(token):
    p = subprocess.run(['/usr/bin/security', 'add-generic-password', '-a', ACCOUNT,
                        '-s', SERVICE, '-U', '-w', token], capture_output=True)
    return p.returncode == 0, p.stderr.decode(errors='ignore').strip()


def save_windows(token):
    try:
        import win32cred
        win32cred.CredWrite({
            'Type': win32cred.CRED_TYPE.GENERIC, 'TargetName': SERVICE,
            'UserName': ACCOUNT,
            'CredentialBlob': token.encode('utf-16'),
            'Persist': win32cred.CRED_PERSIST.SESSION,
        }, 0)
        return True, ''
    except ImportError:
        return False, '需要 pywin32：python -m pip install pywin32'
    except Exception as e:
        return False, str(e)


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('--check', action='store_true', help='只检查环境与密钥状态')
    p.add_argument('--set-key', action='store_true', help='交互输入密钥并保存到本机')
    p.add_argument('--key-from-stdin', action='store_true', help='从标准输入读取密钥（供 agent 传入）')
    a = p.parse_args()

    py_ok = check_python()
    pil_ok = check_pillow()
    if sys.platform == 'darwin':
        stored = macos_key()
        store_type = 'macOS 钥匙串'
    elif os.name == 'nt':
        stored = windows_key()
        store_type = 'Windows 凭据管理器'
    else:
        stored = False
        store_type = '环境变量（推荐）'
    emit(item='key', ok=env_has_key() or stored, stored_in=store_type, env=ENV_KEY)

    if a.check:
        return
    if a.set_key or a.key_from_stdin:
        if not py_ok or not pil_ok:
            emit(status='blocked', message='先满足 Python 与 Pillow 依赖。')
            return
        token = sys.stdin.readline().strip() if a.key_from_stdin else getpass.getpass('请输入 Subnest API Key（不回显）：').strip()
        if not token or len(token) < 8:
            emit(status='error', message='密钥为空或过短，未保存。')
            return
        if sys.platform == 'darwin':
            ok, err = save_macos(token)
        elif os.name == 'nt':
            ok, err = save_windows(token)
        else:
            emit(status='manual', message='请在 shell 配置文件中设置：export %s=你的密钥' % ENV_KEY)
            return
        emit(status='saved' if ok else 'error', store=store_type,
             message='密钥已保存到本机，不会上传到对话。' if ok else '保存失败：'+err)
        return
    emit(status='guide', steps=[
        '1. 打开 https://api.subnest.top/login 注册或登录，按页面提示开通图片能力。',
        '2. 进入 https://api.subnest.top/keys 创建专用密钥并设置额度上限。',
        '3. 在本机运行本脚本的 --set-key，按提示隐藏输入密钥；或设置环境变量 '+ENV_KEY+'。',
        '4. 运行 image_client.py models 只读确认可见型号。',
        '5. 提出生图需求，按提示确认后提交。'
    ])


if __name__ == '__main__':
    main()
