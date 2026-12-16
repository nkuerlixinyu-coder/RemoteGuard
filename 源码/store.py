"""配置、状态、记录和登录信息的读写。

界面和后台守护是两个进程，靠这里的文件沟通：
  config.json   界面写、守护读        status.json    守护写、界面读
  command       界面写、守护取走      events.jsonl   运行记录      history.jsonl  24 小时表盘用
写文件失败只返回 False，绝不抛异常：磁盘满了，监控也不能停。
"""
import base64, ctypes, json, os, stat, sys, time
from ctypes import wintypes
from pathlib import Path

# 测试时换个名字，数据目录、计划任务、互斥锁就全部分开，不会碰到正在运行的守护
NAME = sys.argv[sys.argv.index('--name') + 1] if '--name' in sys.argv[:-1] else 'RemoteGuard'
DATA = Path(os.environ.get('ProgramData', r'C:\ProgramData')) / NAME
if os.environ.get('REMOTEGUARD_DATA') and not getattr(sys, 'frozen', False):      # 跑测试用，打包后的程序不认
    DATA = Path(os.environ['REMOTEGUARD_DATA'])
INTERVALS = (30, 60, 120, 180, 300, 600, 900, 1800)
REBOOT_AFTER = (10, 20, 30, 60, 120)
REBOOT_MAX = (1, 2, 3, 5, 10)             # 一次断开最多自动重启几次
DEFAULTS = {
    'target': '', 'name': '', 'interval': 120,
    'fix_net': True, 'fix_uu': True,
    'reboot': False, 'reboot_after': 30, 'reboot_max': 5, 'keep': ['python.exe', 'MATLAB.exe'],
    'tun': False, 'clash': '',
}


class _Security(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('descriptor', ctypes.c_void_p), ('inherit', wintypes.BOOL)]


def _ours(path):
    """这个文件夹是不是归管理员或系统所有。指到别处去的不算"""
    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    advapi, owner, info = ctypes.windll.advapi32, ctypes.c_void_p(), ctypes.c_void_p()
    if advapi.GetNamedSecurityInfoW(str(path), 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(info)):
        return False
    try:
        return any(advapi.IsWellKnownSid(owner, kind) for kind in (22, 26))      # 系统、管理员组
    finally:
        ctypes.windll.kernel32.LocalFree(info)


def prepare():
    """建数据目录：归管理员所有，只有管理员和系统能读写（里面有登录信息，也决定能不能重启电脑）。
    ProgramData 里谁都能建文件夹，所以已经有了也要看是谁的。不归管理员的挪开，里面的东西不用也不碰"""
    moved = None
    if os.path.lexists(DATA):
        if _ours(DATA):
            return
        moved = DATA.rename(DATA.with_name(f'{NAME}-{time.time_ns()}'))
    security = _Security(ctypes.sizeof(_Security))
    ctypes.windll.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        'O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)', 1, ctypes.byref(security, _Security.descriptor.offset), None)
    if not ctypes.windll.kernel32.CreateDirectoryW(str(DATA), ctypes.byref(security)):
        error = ctypes.WinError()
        if not (DATA.exists() and _ours(DATA)):         # 界面和守护同时在建，另一个先建好了也行
            raise error
    if moved:
        log('info', f'原来的数据文件夹不归管理员所有，已改名为 {moved.name}，重新建了一个')


def read(name, default=None):
    """读不到、写坏了、类型不对，都返回 default"""
    try:
        value = json.loads((DATA / name).read_text('utf8'))
    except (OSError, ValueError):
        return default
    return value if default is None or type(value) is type(default) else default


def write(name, value):
    path = DATA / name
    temp = path.with_name(f'{name}.{os.getpid()}.tmp')
    try:
        with temp.open('w', encoding='utf8') as f:
            json.dump(value, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())        # 落到磁盘再替换，突然断电也不会留下坏文件
    except OSError:
        return False
    for _ in range(10):                 # 另一个进程正好在读时，Windows 会拒绝替换，稍等再试
        try:
            os.replace(temp, path)
            return True
        except OSError:
            time.sleep(0.03)
    return False


def config():
    """读配置。缺的用默认值，类型或取值不对的也退回默认值。"""
    saved = read('config.json', {})
    cfg = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = saved.get(key)
        if type(value) is type(default):
            cfg[key] = value
    if cfg['interval'] not in INTERVALS:
        cfg['interval'] = DEFAULTS['interval']
    if cfg['reboot_after'] not in REBOOT_AFTER:
        cfg['reboot_after'] = DEFAULTS['reboot_after']
    if cfg['reboot_max'] not in REBOOT_MAX:
        cfg['reboot_max'] = DEFAULTS['reboot_max']
    cfg['keep'] = [n for n in cfg['keep'] if isinstance(n, str) and n.strip()]
    return cfg


def update(**changes):
    return write('config.json', {**config(), **changes})


def append(name, row, limit=400_000):
    path = DATA / name
    try:
        if path.exists() and path.stat().st_size > limit:
            os.replace(path, path.with_suffix('.old'))
    except OSError:
        pass                            # 界面正好在读，下次再换
    try:
        with path.open('a', encoding='utf8') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
        return True
    except OSError:
        return False


def tail(name, count):
    rows = []
    for path in ((DATA / name).with_suffix('.old'), DATA / name):
        try:
            lines = path.read_text('utf8').splitlines()
        except OSError:
            continue
        for line in lines[-count:]:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass                    # 断电时可能留下半行
    return rows[-count:]


def log(kind, text):
    """kind: ok 恢复 / bad 异常 / act 动手 / info 其他"""
    return append('events.jsonl', {'t': round(time.time()), 'k': kind, 'm': text})


def command(value=None):
    """界面发命令 command('check')；守护取命令 command()"""
    if value:
        return write('command', value)
    value = read('command')
    if value is not None:
        try:
            (DATA / 'command').unlink()
        except OSError:
            return None                 # 正好被界面占着，下一秒再取
    return value


# ---------- 登录信息：用 Windows 自带的 DPAPI 加密，只能在这台电脑上解开 ----------

class _Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_char))]


def _dpapi(function, raw):
    buffer = ctypes.create_string_buffer(raw, len(raw))
    source, result = _Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), _Blob()
    # 5 = 不弹窗 | 本机范围（守护以系统身份运行，也要能解开）
    if not getattr(ctypes.windll.crypt32, function)(ctypes.byref(source), None, None, None, None, 5, ctypes.byref(result)):
        raise OSError('DPAPI 失败')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def save_login(cred):
    return write('login.json', base64.b64encode(_dpapi('CryptProtectData', json.dumps(cred).encode())).decode())


def login():
    try:
        return json.loads(_dpapi('CryptUnprotectData', base64.b64decode(read('login.json', ''), validate=True)))
    except (OSError, ValueError, TypeError):
        return {}
