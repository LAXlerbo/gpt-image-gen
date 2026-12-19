#!/usr/bin/env python3
"""编写自包含的动画 HTML 插画（内嵌 SVG + CSS + JS），并做安全校验。"""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import sys

from wire import HOST, LIMIT, Stop, key, restrict_umask

DEFAULT = 'gpt-6.3-astra'

SPEC = """Write ONE self-contained HTML file containing an animated SVG illustration.

Output raw HTML only, with no prose and no markdown fence. Requirements:
- Complete document: <!doctype html><html lang="zh-CN"><head>...</head><body>...</body></html>
- <meta charset="utf-8"> and a <style> block in <head>
- One inline <svg viewBox="0 0 1440 900" xmlns="http://www.w3.org/2000/svg"> in <body>
- Use <defs> with <linearGradient>, <pattern>, <g id="..."> and <use href="#..."> for reusable geometry
- Animate with inline <animate>/<animateTransform> (SMIL) and/or a single <script> using requestAnimationFrame
- All references internal (#id). No external images, fonts, scripts, stylesheets or network calls
- No fetch/XHR/WebSocket/import/eval/Function, no event handlers that send data, no localStorage
- Flat vector illustration style: clean uniform outlines, solid fills with light gradients, layered parallax
- Detailed subject with background, coherent composition, centered and fully in viewBox
- Respect prefers-reduced-motion: reduce where practical

Subject: {prompt}

Return only the HTML document."""


def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def validate(doc):
    if len(doc) > 2 * 1024 * 1024:
        raise Stop('HTML 超过 2 MiB。')
    text = doc.decode('utf-8')
    low = text.lower()
    if not re.search(r'<!doctype\s+html>', low) or '<html' not in low or '</html>' not in low:
        raise Stop('不是完整的 HTML 文档。')
    if '<svg' not in low or '</svg>' not in low:
        raise Stop('HTML 中未找到内嵌 SVG。')
    for bad in ('fetch(', 'xmlhttprequest', 'websocket', 'importscripts', 'eval(', 'new function',
                'localstorage', 'sessionstorage', 'document.cookie', 'window.open', '<iframe',
                'src="http', 'href="http', '@import', 'url(http'):
        if bad in low:
            raise Stop(f'HTML 含不允许的外部或动态行为：{bad}')
    for attr in re.findall(r'\bon[a-z]+\s*=', low):
        raise Stop('HTML 含事件处理器，已拒绝。')
    external = re.findall(r'(?:href|src)\s*=\s*"(?!#)([^"]+)"', text)
    if external:
        raise Stop('HTML 含外部资源引用，已拒绝。')
    try:
        import xml.etree.ElementTree as ET
        svg = re.search(r'<svg\b.*?</svg>', text, re.S).group(0)
        ET.fromstring(svg)
    except Exception:
        raise Stop('内嵌 SVG 不是合法 XML。')
    return True


def call(model, prompt, token):
    body = json.dumps({
        'model': model,
        'messages': [
            {'role': 'system', 'content': 'You write precise, self-contained animated SVG illustrations as a single HTML file.'},
            {'role': 'user', 'content': SPEC.format(prompt=prompt)},
        ],
        'temperature': 0.4,
        'max_tokens': 16000,
    }, ensure_ascii=False).encode()
    conn = http.client.HTTPSConnection(HOST, timeout=300)
    try:
        conn.request('POST', '/v1/chat/completions', body=body,
                     headers={'Authorization': 'Bearer ' + token,
                              'Content-Type': 'application/json', 'Accept': 'application/json'})
        resp = conn.getresponse()
        if resp.status != 200:
            err = Stop(f'HTTP {resp.status}：文本接口未返回内容。')
            err.state = {400:'parameters',401:'auth',402:'balance',403:'permission',404:'unavailable',429:'limited'}.get(resp.status,'unknown')
            raise err
        obj = json.loads(resp.read(LIMIT + 1))
        choices = obj.get('choices') or []
        if not choices:
            raise Stop('未返回文本内容。')
        return choices[0]['message']['content']
    finally:
        conn.close()


def extract(text):
    m = re.search(r'<!doctype\s+html>.*?</html>', text, re.S | re.I)
    if not m:
        raise Stop('模型未输出完整 HTML 文档。')
    doc = m.group(0).strip().encode('utf-8')
    validate(doc)
    return doc


def main():
    restrict_umask()
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('prompt')
    p.add_argument('--model', default=DEFAULT)
    p.add_argument('--output-dir', type=Path, default=Path.cwd())
    p.add_argument('--prefix', default='animation')
    p.add_argument('--submit', action='store_true')
    a = p.parse_args()
    if not re.fullmatch(r'[\w-][\w.-]{0,99}', a.prefix) or not a.output_dir.is_dir():
        raise Stop('请指定已有目录和简短文件名前缀。')
    dst = a.output_dir.resolve() / (a.prefix + '.html')
    if dst.exists() or dst.is_symlink():
        raise Stop('文件已存在，请更换前缀。')
    if not a.submit:
        emit(status='preview', model=a.model, output=str(dst), billing='提交后按 SubNest 账户计费。')
        return
    with dst.open('xb') as f:
        f.write(extract(call(a.model, a.prompt, key())))
    emit(status='delivered', file=str(dst), model=a.model, format='html', resubmit=False)


if __name__ == '__main__':
    try:
        main()
    except Stop as e:
        emit(status=getattr(e, 'state', 'stopped'), message=str(e), resubmit=False)
        sys.exit(1)
    except Exception as e:
        emit(status='error', kind=type(e).__name__, message=str(e)[:300], resubmit=False)
        sys.exit(1)
