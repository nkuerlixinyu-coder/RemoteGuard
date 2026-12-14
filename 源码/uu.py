"""UU 远程的云端接口：查设备在不在线、扫码登录。

接口和签名规则移植自 VallierDev/uu-remote-linux (GPL-3.0)，2026 年 12 月用 Python 重写，只留查状态和登录。本文件同样按 GPL-3.0 授权。
"""
import base64, hashlib, hmac, http.client, json, platform, ssl, time, urllib.error, urllib.request, uuid

import truststore

BASE = 'https://api.nrd.nie.163.com'
# 官方 PC 客户端内置的公共签名密钥，所有用户都一样，不是个人凭据
SIGN_KEY = b'alWiSzXZTLu3WfFnw13uBru3'
VERSION, VERSION_CODE = '4.50.0.6652', '6652'
TOKEN_INVALID, QR_EXPIRED = 1120, 1190

# 不走系统代理：代理节点坏了不该影响"在不在线"的判断。
# 证书交给 Windows 验证：Python 只认电脑里已经有的根证书，新装的系统常常缺，Windows 自己会补上
_http = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))


class Expired(Exception):
    """登录已失效，需要重新扫码"""


class Unreachable(Exception):
    """没拿到有效回答（断网、超时、接口异常），不能说明设备离线"""


class NoAnswerYet(Unreachable):
    """请求送到了，服务器还没回答。等扫码时这是正常的"""


class CodeExpired(Unreachable):
    """二维码过期（约 5 分钟）"""


def _call(method, path, cred, body=None, timeout=12):
    text = '' if body is None else json.dumps(body, ensure_ascii=False, separators=(',', ':'))
    params = {
        'x-param-plat': '1', 'x-param-vn': VERSION, 'x-param-vc': VERSION_CODE,
        'x-param-pkgn': 'com.netease.gameviewer', 'x-param-chn': 'gwqd',
        'x-param-lang': 'zh-CN', 'x-param-cnt': 'CN', 'x-param-ts': str(int(time.time())),
    }
    for key in ('client_id', 'device_id', 'system_id', 'user_id'):
        if cred.get(key):
            params['x-param-' + key.replace('_', '-')] = cred[key]
    signed = method + path + '&'.join(f'{k}={v}' for k, v in sorted(params.items())) + text
    headers = {
        **params, 'Content-Type': 'application/json', 'Accept': 'application/json',
        'User-Agent': f"UURemote/{'.'.join(VERSION.split('.')[:3])} (Windows NT 10.0; Win64; x64)",
        'X-Param-SIGN': hmac.new(SIGN_KEY, signed.encode(), hashlib.sha256).hexdigest(),
    }
    if cred.get('token'):
        headers |= {
            'Authorization': 'Bearer ' + cred['token'], 'X-CSRF-TOKEN': cred['csrf'],
            'Cookie': f"nrd_access_token={cred['token']}; nrd_csrf_access_token={cred['csrf']}",
        }
    request = urllib.request.Request(BASE + path, text.encode() or None, headers, method=method)
    try:
        try:
            with _http.open(request, timeout=timeout) as reply:
                status, raw = reply.status, reply.read()
        except urllib.error.HTTPError as error:     # 4xx 也带业务码，要读出来
            status, raw = error.code, error.read()
    except TimeoutError:                        # 连接阶段的超时会被包成 URLError，到不了这里
        raise NoAnswerYet from None
    except (OSError, http.client.HTTPException) as error:   # 断网、证书不对、连接重置
        raise Unreachable(type(error).__name__) from None
    try:
        data = json.loads(raw)
        code = data['code']
    except (ValueError, KeyError, TypeError):
        raise Unreachable(f'http {status}') from None
    if code == TOKEN_INVALID:
        raise Expired
    if code == QR_EXPIRED:
        raise CodeExpired
    if status != 200 or code:
        raise Unreachable(f'http {status} code {code}')
    result = data.get('data')
    return result if isinstance(result, dict) else {}


def devices(cred):
    """账号下绑定的电脑。online 为 None 表示平台给了不认识的状态；session 是正在远程它的人"""
    rows = _call('GET', '/api/v1/device/list', cred).get('my_binded_devices')
    try:
        return [_device(r) for r in rows if isinstance(r, dict) and r.get('device_id')]
    except (TypeError, ValueError):             # 接口改版了，当作查不到，改看本机的连接
        raise Unreachable('设备列表格式变了') from None


def _device(row):
    online = {'CONNECTED': True, 'DISCONNECTED': False}.get(row.get('status'))
    if online and row.get('publisher_availability_status') == 'offline':
        online = False                          # 平台连着，但被控端没准备好，别人照样连不进来
    people = [p for p in row.get('participants_info') or [] if isinstance(p, dict)]
    return {
        'id': str(row['device_id']), 'name': row.get('alias') or '未命名设备', 'online': online,
        'session': {'name': people[0].get('alias') or '另一台设备', 'seconds': int(people[0].get('controlled_time') or 0)} if people else None,
        'updating': bool(row.get('update_started_at')),
    }


def _claims(token):
    part = token.split('.')[1]
    return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))


class QrLogin:
    """扫码登录。new_code() 拿二维码内容，poll() 反复调用直到返回 'done'。"""

    def __init__(self, old=None):
        # 沿用旧的设备身份，重新登录时账号里不会多出一台设备
        self.cred = {k: v for k, v in (old or {}).items() if k in ('client_id', 'system_id', 'machine_guid', 'device_id')}
        self.cred.setdefault('client_id', str(uuid.uuid4()))
        self.cred.setdefault('system_id', str(uuid.uuid4()).upper())
        self.cred.setdefault('machine_guid', str(uuid.uuid4()))
        self.url = self.ticket = None
        self.status = 1

    def new_code(self):
        if not self.cred.get('device_id'):
            self.cred['device_id'] = _call('POST', '/api/v1/device/windows/init', self.cred, {
                'name': 'RemoteGuard', 'client_id': self.cred['client_id'], 'system_id': self.cred['system_id'],
                'machine_guid': self.cred['machine_guid'], 'os': f'{platform.system()} {platform.release()}',
                'base_board': 'Unknown', 'cpu': platform.processor() or 'Unknown', 'video': ['Unknown'],
                'mac': '', 'memory': 0, 'screen': '1920x1080'})['device_id']
        data = _call('POST', '/api/v1/qrcode/gen/login', self.cred, timeout=20)
        self.url, self.ticket, self.status = data['qrcode_jump_url'], data.get('status_query_ticket') or data['token'], 1
        return self.url

    def poll(self):
        """问一次扫码进度，没有变化时服务器会一直拖着不回答，等 45 秒就重新问。返回 waiting / scanned / renew / done"""
        query = {'token': self.ticket, 'qrcode_jump_url': self.url, 'login_status': self.status}
        try:
            status = _call('POST', '/api/v1/qrcode/login/status', self.cred, query, timeout=45).get('status')
        except NoAnswerYet:
            status = self.status
        except CodeExpired:
            return 'renew'
        if status in (1, 2):
            self.status = status
            return 'scanned' if status == 2 else 'waiting'
        if status != 4:
            return 'renew'
        data = _call('POST', '/api/v1/login/by_qrcode', self.cred, {'token': self.ticket, 'qrcode_jump_url': self.url}, timeout=60)
        self.cred |= {'token': data['token'], 'user_id': data['user_id'], 'csrf': _claims(data['token'])['csrf']}
        return 'done'
