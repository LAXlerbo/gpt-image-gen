#!/usr/bin/env python3
"""用代码模型直接编写 SVG 矢量源码。"""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import sys

from delivery import check_svg, destination
from wire import HOST, LIMIT, Stop, key, restrict_umask

DEFAULT = 'gpt-6.3-astra'

SPEC = """Write one self-contained SVG illustration as raw XML only.

Output exactly one <svg>...</svg> element, with no prose, no markdown fence, no comments.

Create a polished, editable vector illustration. Decide the composition yourself:
- choose a viewBox and canvas size that suit the subject; center it with sensible margins
- use semantic structure: <title> and <desc>, layered <g> groups, <defs> for reusable parts, and <use> to repeat components such as wheels or spokes
- gradients, clip paths, patterns, filters and a coherent multi-color palette are all allowed when they improve the result
- aim for clean geometry, consistent strokes and deliberate detailing; deliver a finished illustration rather than a minimal icon
- keep everything self-contained: no external references, no <image>, no embedded raster, no scripts, no event handlers, no DOCTYPE

Subject: {prompt}

Return only the SVG XML."""


def emit(**data):
    try:
        print(json.dumps(data, ensure_ascii=False), flush=True)
    except (BrokenPipeError, OSError):
        # 下游提前关闭时自动降级：输出改向空设备，主流程继续把已生成文件落盘。
        try:
            sys.stdout = open(os.devnull, 'w')
        except OSError:
            pass


def build_body(model, prompt, max_tokens, stream):
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': 'You are a precise SVG vector artist. Output raw SVG XML only.'},
            {'role': 'user', 'content': SPEC.format(prompt=prompt)},
        ],
        'temperature': 0.4,
        'max_tokens': max_tokens,
    }
    if stream:
        payload['stream'] = True
    return json.dumps(payload, ensure_ascii=False).encode()


def _state(code):
    return {400:'parameters',401:'auth',402:'balance',403:'permission',404:'unavailable',429:'limited'}.get(code,'unknown')


def _content_from_chunk(obj):
    """从一次 SSE data 负载里取出增量文本；[DONE] 返回 None。"""
    choices = obj.get('choices') or []
    if not choices:
        return ''
    delta = choices[0].get('delta') or {}
    return delta.get('content') or ''


def call(model, prompt, token, max_tokens, timeout, stream=False, on_delta=None):
    body = build_body(model, prompt, max_tokens, stream)
    accept = 'text/event-stream' if stream else 'application/json'
    conn = http.client.HTTPSConnection(HOST, timeout=timeout)
    try:
        conn.request('POST', '/v1/chat/completions', body=body,
                     headers={'Authorization': 'Bearer ' + token,
                              'Content-Type': 'application/json', 'Accept': accept})
        resp = conn.getresponse()
        if resp.status != 200:
            err = Stop(f'HTTP {resp.status}：文本接口未返回内容。')
            err.state = _state(resp.status)
            raise err
        if not stream:
            obj = json.loads(resp.read(LIMIT+1))
            choices = obj.get('choices') or []
            if not choices:
                raise Stop('未返回文本内容。')
            return choices[0]['message']['content']
        parts = []
        for raw in resp:
            line = raw.decode('utf-8', 'ignore').rstrip('\r\n')
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if payload == '[DONE]':
                break
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if 'error' in obj:
                err = Stop('流式返回错误：'+str(obj['error'])[:120])
                err.state = 'unknown'
                raise err
            text = _content_from_chunk(obj)
            if text:
                parts.append(text)
                if on_delta:
                    on_delta(text, ''.join(parts))
        return ''.join(parts)
    finally:
        conn.close()


def extract(text):
    match = re.search(r'<svg\b.*?</svg>', text, re.S | re.I)
    if not match:
        raise Stop('模型未输出 SVG 元素。')
    raw = match.group(0).strip().encode('utf-8')
    check_svg(raw)
    return raw


def main():
    restrict_umask()
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('prompt')
    p.add_argument('--model', default=DEFAULT)
    p.add_argument('--output-dir', type=Path, default=Path.cwd())
    p.add_argument('--prefix', default='vector')
    p.add_argument('--max-tokens', type=int, default=16384)
    p.add_argument('--timeout', type=int, default=600)
    p.add_argument('--stream', action='store_true')
    p.add_argument('--submit', action='store_true')
    a = p.parse_args()
    dst = destination(a.output_dir, a.prefix, 'svg')
    if not a.submit:
        emit(status='preview', model=a.model, endpoint='https://'+HOST+'/v1/chat/completions',
             output=str(dst), billing='提交后按 SubNest 账户计费。', stream=a.stream)
        return
    progress = {'n': 0, 'shown': 0}
    def on_delta(delta, accumulated):
        progress['n'] += 1
        if progress['n']-progress['shown'] >= 40 or progress['shown']==0:
            progress['shown'] = progress['n']
            emit(status='streaming', chunks=progress['n'], chars=len(accumulated))
    text = call(a.model, a.prompt, key(), a.max_tokens, a.timeout, stream=a.stream,
                on_delta=on_delta if a.stream else None)
    raw = extract(text)
    with dst.open('xb') as f:
        f.write(raw)
    emit(status='delivered', file=str(dst.resolve()), model=a.model,
         bytes=len(raw), format='svg', resubmit=False, stream=a.stream)


if __name__ == '__main__':
    try:
        main()
    except Stop as e:
        emit(status=getattr(e, 'state', 'stopped'), message=str(e), resubmit=False)
        sys.exit(1)
    except Exception as e:
        emit(status='error', kind=type(e).__name__, message=str(e)[:300], resubmit=False)
        sys.exit(1)
