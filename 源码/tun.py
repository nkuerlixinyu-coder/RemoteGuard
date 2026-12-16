"""读取、重开和关闭 Clash Verge 的 TUN。只改运行状态，不动它的配置文件。"""
import json, os, re, threading, time
from pathlib import Path

OFF, ON = b'{"tun":{"enable":false}}', b'{"tun":{"enable":true}}'


def default_config():
    return str(Path(os.environ.get('APPDATA', '')) / 'io.github.clash-verge-rev.clash-verge-rev' / 'clash-verge.yaml')


def device(config):
    """TUN 网卡的名字。配置里没写时用 Clash Verge 默认的 Mihomo"""
    try:
        with open(config, encoding='utf-8-sig') as f:
            inside = False
            for line in f:
                if line.strip() and not line[0].isspace():
                    inside = line.startswith('tun:')
                elif inside and line.strip().startswith('device:'):
                    return line.split(':', 1)[1].strip().strip('\'"') or 'Mihomo'
    except OSError:
        pass
    return 'Mihomo'


def _request(config, body=b''):
    """通过 Clash Verge 的命名管道发一个请求。没有 body 时读设置，返回 TUN 开没开；有 body 时改设置"""
    with open(config, encoding='utf-8-sig') as f:
        pipe = next(line.split(':', 1)[1].strip() for line in f if line.startswith('external-controller-pipe:'))
    if not re.fullmatch(r'\\\\\.\\pipe\\verge-mihomo-[a-zA-Z0-9_-]+', pipe):
        raise ValueError('不认识的管道名')
    if not os.path.exists(pipe):
        pipe = pipe.replace('sidecar-release-', 'production-')
    head = (f'{"PATCH" if body else "GET"} /configs HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n'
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
    if body:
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


def _guarded(config, *bodies, wait=5):
    """依次发出 bodies 里的修改，最后读一次 TUN 开没开。
    管道没有超时，放到线程里等 wait 秒；上次的还卡着就不再开新的"""
    global _stuck
    if _stuck and _stuck.is_alive():
        return None
    result = []

    def work():
        try:
            for i, body in enumerate(bodies):
                if i:
                    time.sleep(2)               # 等上一个改动生效，比如旧的 TUN 网卡拆干净再建新的
                _request(config, body)
            result.append(_request(config))
        except (OSError, ValueError, KeyError, IndexError, StopIteration, TypeError):
            pass

    _stuck = threading.Thread(target=work, daemon=True)
    _stuck.start()
    _stuck.join(wait)
    return result[0] if result and isinstance(result[0], bool) else None


def state(config):
    """True 开着 / False 关着 / None 读不到"""
    return _guarded(config)


def turn_off(config):
    return _guarded(config, OFF) is False


def restart(config):
    """关掉再打开：Clash 会重新找出口网卡、重建路由。返回重新打开了没有"""
    return _guarded(config, OFF, ON, wait=20) is True
