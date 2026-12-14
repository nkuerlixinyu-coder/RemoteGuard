"""读取和关闭 Clash Verge 的 TUN。只改运行状态，不动它的配置文件。"""
import json, os, re, threading
from pathlib import Path


def default_config():
    return str(Path(os.environ.get('APPDATA', '')) / 'io.github.clash-verge-rev.clash-verge-rev' / 'clash-verge.yaml')


def _request(config, disable):
    with open(config, encoding='utf-8-sig') as f:
        pipe = next(line.split(':', 1)[1].strip() for line in f if line.startswith('external-controller-pipe:'))
    if not re.fullmatch(r'\\\\\.\\pipe\\verge-mihomo-[a-zA-Z0-9_-]+', pipe):
        raise ValueError('不认识的管道名')
    if not os.path.exists(pipe):
        pipe = pipe.replace('sidecar-release-', 'production-')
    body = b'{"tun":{"enable":false}}' if disable else b''
    head = (f'{"PATCH" if disable else "GET"} /configs HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n'
            f'Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n')
    reply = bytearray()
    with open(pipe, 'r+b', buffering=0) as s:
        s.write(head.encode() + body)
        while len(reply) < 2 ** 20:
            try:
                data = s.read(8192)
            except BrokenPipeError:
                break
            if not data:
                break
            reply.extend(data)
    head, raw = bytes(reply).split(b'\r\n\r\n', 1)
    if int(head.split()[1]) not in (200, 204):
        raise ValueError('Clash 拒绝了请求')
    if disable:
        return None
    if b'transfer-encoding: chunked' in head.lower():
        parts = []
        while raw:
            size, raw = raw.split(b'\r\n', 1)
            if not int(size, 16):
                break
            parts.append(raw[:int(size, 16)])
            raw = raw[int(size, 16) + 2:]
        raw = b''.join(parts)
    return json.loads(raw)['tun']['enable']


_stuck = None


def _guarded(config, disable):
    """管道没有超时，放到线程里等 5 秒；上次的还卡着就不再开新的"""
    global _stuck
    if _stuck and _stuck.is_alive():
        return None
    result = []

    def work():
        try:
            if disable:
                _request(config, True)
            result.append(_request(config, False))
        except (OSError, ValueError, KeyError, IndexError, StopIteration, TypeError):
            pass

    _stuck = threading.Thread(target=work, daemon=True)
    _stuck.start()
    _stuck.join(5)
    return result[0] if result and isinstance(result[0], bool) else None


def state(config):
    """True 开着 / False 关着 / None 读不到"""
    return _guarded(config, False)


def turn_off(config):
    return _guarded(config, True) is False
