"""判断 UU 能不能连上、连不上时怎么恢复，以及后台守护的主循环。

恢复顺序：修复网络 → 重启 UU → 重启电脑（默认关闭）。每步之后都重新检查，恢复就停。
拿不准的时候一律不动手。
"""
import ctypes, math, os, threading, time
from dataclasses import asdict, dataclass
from types import SimpleNamespace

import psutil

import store, tun, uu, windows

VERSION = '2.2.0'
CONFIRM = {'net': 15, 'offline': 30, 'host': 90}    # 异常持续这么多秒才动手。UU 停了可能是它在自己更新，多等一会儿
RETRY = 600                                         # 同一种修复至少隔 10 分钟，试过 3 次后放慢到每小时一次
COUNTDOWN = 60                                      # 重启电脑前的倒计时
REBOOT_GAP = 6 * 3600                               # 两次重启电脑至少隔 6 小时


@dataclass
class Look:
    """一次检查看到的事实"""
    service: str = 'running'        # running / stopped / missing 没装 UU / 其他过渡状态
    process: bool = True            # 被控进程在不在
    link: bool | None = True        # 它和网易服务器的长连接在不在
    cloud: str = 'online'           # online / offline / expired 登录失效 / gone 账号里没这台 / unreachable 查不到
    net: str = 'ok'                 # ok / portal 要登录才能上网（校园网、酒店）/ down
    session: dict | None = None     # 谁正在远程
    updating: bool = False          # UU 正在升级
    tun: bool | None = None         # Clash 的 TUN，没开启防失联时不看


def look(cfg, cred):
    hosts = windows.processes(windows.HOST)
    seen = Look(windows.service(), bool(hosts), windows.linked(hosts))
    if cfg['tun']:
        seen.tun = tun.state(cfg['clash'])
    if not cred.get('token'):
        seen.cloud = 'expired'
        seen.net = windows.internet()
        return seen
    try:
        mine = next((d for d in uu.devices(cred) if d['id'] == cfg['target']), None)
        if mine is None:
            seen.cloud = 'gone'
        else:
            seen.cloud = {True: 'online', False: 'offline'}.get(mine['online'], 'unreachable')
            seen.session, seen.updating = mine['session'], mine['updating']
    except uu.Expired:
        seen.cloud = 'expired'
    except uu.Unreachable:
        seen.cloud, seen.net = 'unreachable', windows.internet()
    return seen


def judge(s):
    """ok 能连上 / host 本机 UU 没在跑 / net 上不了网 / offline 掉线 / missing 没装 UU / unknown 说不准"""
    if s.service == 'missing':
        return 'missing'
    if s.service == 'stopped' or not s.process:
        return 'host'
    if s.cloud == 'online':
        return 'ok'
    if s.net != 'ok':
        return 'net'
    if s.cloud == 'offline' or s.link is False:
        return 'offline'
    return 'ok' if s.link else 'unknown'        # 平台查不到时，用本机的长连接判断


def describe(kind, s):
    return {
        'host': 'UU 服务停了' if s.service == 'stopped' else 'UU 的被控进程不见了',
        'net': '网络需要重新登录认证' if s.net == 'portal' else '电脑上不了网',
        'offline': '平台显示这台电脑离线' if s.cloud == 'offline' else 'UU 和服务器断开了',
        'missing': '没有找到 UU 远程', 'unknown': '暂时判断不了能不能连上',
    }[kind]


def span(seconds):
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f'{seconds} 秒'
    if seconds < 3600:
        return f'{seconds // 60} 分钟'
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    if hours >= 24:
        return f'{hours // 24} 天 {hours % 24} 小时'
    return f'{hours} 小时 {minutes} 分钟' if minutes else f'{hours} 小时'


class Engine:
    """恢复流程。act 提供真正动手的函数，log(类别, 文字) 记录，clock 返回秒数；测试时全部换成假的。"""

    def __init__(self, act, log, clock=time.monotonic):
        self.act, self.log, self.clock = act, log, clock
        self.kind = None            # 当前的异常，None 为正常
        self.began = 0              # 这次异常从什么时候开始
        self.offline_at = 0         # 平台从什么时候起明确说离线
        self.act_at = 0             # 在这之前先等着复查
        self.quiet_until = 0        # 在这之前只看不动手（刚开机、网刚恢复）
        self.last = {'net': -math.inf, 'uu': -math.inf}
        self.tries = {'net': 0, 'uu': 0}        # 这次异常里各修过几次
        self.fixed = ''             # 刚做完哪种修复，等着看有没有用
        self.good = 0
        self.reboot_at = 0
        self.lock_before = None
        self.said = set()
        self.tun_on, self.tun_until = None, 0

    def step(self, s, cfg):
        """根据这次看到的情况行动，返回过几秒再检查"""
        now, kind = self.clock(), judge(s)
        self._watch_tun(s.tun, now)
        if kind == 'ok':
            return self._fine(cfg, now)
        self.good = 0
        if kind != self.kind:
            self._enter(kind, now)
        if not (self.fixed and now < self.act_at):      # 刚修完，连接还在恢复，先不下结论
            self._once(describe(kind, s), 'info' if kind == 'unknown' else 'bad')
        if s.net != 'ok':
            self.offline_at = 0
        elif s.cloud == 'offline':
            self.offline_at = self.offline_at or now
        if self.reboot_at:
            return self._countdown(s, cfg, now)
        soon = min(cfg['interval'], 60)
        if kind in ('missing', 'unknown'):
            return soon                         # 说不准就只看着
        pause = max(self.act_at, self.quiet_until) - now
        if pause > 0:
            return min(soon, 15, max(1, math.ceil(pause)))      # 等待时看勤一点，恢复了马上知道
        if self.fixed:
            self.log('bad', f"{self.fixed}{' ' if self.fixed[-1].isascii() else ''}后还是没有恢复")
            self.fixed = ''
        if s.tun and now < self.tun_until and kind != 'host':
            self.tun_until = 0
            done = self.act.tun_off()
            self.log('act', '刚开启的 TUN 让电脑断开了，已自动关闭它' if done else '刚开启的 TUN 让电脑断开了，但没能关闭它')
            return self._settle(15, '关闭 TUN' if done else '')
        if kind == 'net':
            return self._fix_net(s, cfg, now)
        return self._fix_uu(s, cfg, now, soon)

    def woke(self):
        """电脑刚睡醒：睡着的时间不算离线，先给网络和 UU 两分钟恢复"""
        now = self.clock()
        self.cancel('电脑刚睡醒', undo=True)
        self.began, self.offline_at, self.quiet_until = now, 0, max(self.quiet_until, now + 120)

    # ---------- 状态变化 ----------

    def _enter(self, kind, now):
        if self.kind == 'net':                  # 网刚恢复，先给 UU 两分钟自己连回来
            self.quiet_until = max(self.quiet_until, now + 120)
        if self.kind in (None, 'unknown', 'missing'):
            self.began, self.tries = now, {'net': 0, 'uu': 0}
            self.said.clear()
        self.kind = kind
        if kind == 'offline' and self.fixed == '重启 UU' and now < self.act_at:
            return                              # UU 刚启动，平台还没更新，接着等
        self.fixed, self.act_at = '', now + CONFIRM.get(kind, 0)

    def _fine(self, cfg, now):
        if self.reboot_at:
            self.cancel('已恢复在线')
        if self.kind in CONFIRM:
            self.log('ok', f'已恢复在线，中断了 {span(now - self.began)}')
        self.kind, self.offline_at, self.fixed = None, 0, ''
        self.good += 1
        if self.good == 2:
            self._unlatch()
        return min(cfg['interval'], 15) if now < self.tun_until else cfg['interval']

    def _watch_tun(self, on, now):
        if on and self.tun_on is False and self.good:
            self.tun_until = now + 120          # 刚打开 TUN，接下来两分钟盯紧一点
        if on is False:
            self.tun_until = 0
        if on is not None:
            self.tun_on = on

    def _settle(self, seconds, what=''):
        """修完等几秒再下结论，从动作做完开始算"""
        self.act_at, self.fixed = self.clock() + seconds, what
        return min(seconds, 15)

    def _once(self, text, level='info'):
        """同一句话在一次异常里只记一遍"""
        if text not in self.said:
            self.said.add(text)
            self.log(level, text)

    def _due(self, name, now):
        """轮到再修一次了吗。先记下再动手，这样动作出错也不会反复重试"""
        if now - self.last[name] < (RETRY if self.tries[name] < 3 else 3600):
            return False
        self.tries[name] += 1
        self.last[name] = now
        return True

    # ---------- 三步恢复 ----------

    def _fix_net(self, s, cfg, now):
        if s.net == 'down' and cfg['fix_net'] and self._due('net', now):
            ok, what = self.act.fix_network()
            self.last['net'] = self.clock()
            self.log('act', f'修复网络：{what}' + ('' if ok else '。没有完全成功'))
            return self._settle(20, '修复网络')
        return min(cfg['interval'], 30)

    def _fix_uu(self, s, cfg, now, soon):
        if s.updating and now - self.began < 900:
            self._once('UU 正在更新，先等它完成')
            return 30
        if cfg['fix_uu'] and self.kind == 'offline' and now - self.began < 600 and self.act.streaming():
            self._once('看起来有人正在远程，先不重启 UU')
            return 30
        if cfg['fix_uu'] and self._due('uu', now):
            ok, note = self.act.restart_uu()
            self.last['uu'] = self.clock()
            self.log('act' if ok else 'bad', '已重启 UU，等它重新上线' + note if ok else '重启 UU 没有成功：' + note)
            return self._settle(60, '重启 UU' if ok else '')
        return self._fix_pc(s, cfg, now, soon)

    def _fix_pc(self, s, cfg, now, soon):
        # 只有平台明确说离线、网络正常、重启 UU 也没用，并且持续够久，才轮到重启电脑
        if not cfg['reboot'] or s.cloud != 'offline' or s.net != 'ok' or (cfg['fix_uu'] and not self.tries['uu']):
            return soon
        if now - self.offline_at < cfg['reboot_after'] * 60:
            return soon
        if self._locked():
            self._once('之前重启过或取消过，先不再重启电脑')
            return soon
        name = self.act.busy(cfg['keep'])
        if name:
            self._once(f'{name} 正在运行，先不重启电脑')
            return soon
        self.lock_before = store.read('reboot.json')
        if not store.write('reboot.json', {'t': time.time(), 'latched': True}):
            self._once('存不下重启记录，为防止反复重启，先不重启电脑')
            return soon
        if not self.act.reboot(COUNTDOWN):
            self._once('Windows 拒绝了重启请求', 'bad')
            self._undo()
            return soon
        self.reboot_at = self.clock() + COUNTDOWN
        self.log('act', f'一直没有恢复，{COUNTDOWN} 秒后重启电脑')
        return 5

    def _countdown(self, s, cfg, now):
        if now > self.reboot_at + 180:
            self.reboot_at = 0
            self.log('bad', '电脑没有按计划重启，不再尝试')
            return 60
        if not cfg['reboot']:
            self.cancel('重启开关已关闭')
        elif judge(s) not in ('host', 'offline') or s.net != 'ok':
            self.cancel('情况有变化', undo=True)
        else:
            name = self.act.busy(cfg['keep'])
            if name:
                self.cancel(f'{name} 正在运行', undo=True)
        return 5

    def cancel(self, reason, undo=False):
        """取消倒计时。undo=False 时，这次离线期间不会再重启电脑"""
        if not self.reboot_at:
            return
        self.act.cancel_reboot()
        self.reboot_at = 0
        if undo:
            self._undo()
        self.log('info', f'已取消重启电脑：{reason}')

    # ---------- 防循环重启 ----------

    def _undo(self):
        store.write('reboot.json', self.lock_before or {'t': 0, 'latched': False})

    def _locked(self):
        if not (store.DATA / 'reboot.json').exists():
            return False
        try:
            lock = store.read('reboot.json')
            return lock['latched'] or time.time() - lock['t'] < REBOOT_GAP
        except (KeyError, TypeError):
            return True                         # 记录坏了，按重启过处理

    def _unlatch(self):
        lock = store.read('reboot.json')
        if isinstance(lock, dict) and lock.get('latched'):
            store.write('reboot.json', {**lock, 'latched': False})

    def view(self):
        """给界面看的进度，时间换算成时间戳"""
        shift = time.time() - self.clock()
        at = lambda t: round(t + shift) if t and math.isfinite(t) else 0
        return {'kind': self.kind, 'began': at(self.began) if self.kind else 0, 'tries': self.tries if self.kind else {'net': 0, 'uu': 0},
                'wait_until': at(max(self.act_at, self.quiet_until)), 'offline_at': at(self.offline_at),
                'reboot_at': at(self.reboot_at), 'locked': self._locked()}


# ---------- 后台守护 ----------

def real_actions():
    return SimpleNamespace(
        fix_network=windows.fix_network, restart_uu=windows.restart_uu, streaming=windows.streaming, busy=windows.busy,
        reboot=windows.reboot, cancel_reboot=windows.cancel_reboot, tun_off=lambda: tun.turn_off(store.config()['clash']))


class Recorder:
    """把每次检查写成 status.json（当前）和 history.jsonl（24 小时表盘）"""

    def __init__(self):
        self.mark = None
        self.cloud = None
        self.since = time.time()
        last = store.read('status.json', {})
        if last.get('at') and time.time() - last['at'] > last.get('wait', 120) + 120:
            store.append('history.jsonl', {'t': last['at'], 'v': 'off'})        # 中间这段没人看着
        elif last.get('kind') is None and last.get('since'):
            self.mark, self.since = 'ok', last['since']                         # 守护只是重启了一下，接着算

    def save(self, seen, engine, wait):
        now = round(time.time())
        mark = {None: 'ok', 'net': 'net', 'unknown': 'off', 'missing': 'off'}.get(engine.kind, 'bad')
        if mark != self.mark:
            store.append('history.jsonl', {'t': now, 'v': mark})
            self.mark, self.since = mark, now
        if seen.cloud != self.cloud and seen.cloud in ('expired', 'gone'):
            store.log('info', 'UU 登录已失效，改用本机连接判断' if seen.cloud == 'expired' else '账号里找不到这台电脑，请重新选择')
        self.cloud = seen.cloud
        if seen.session:
            store.write('session.json', {'name': seen.session['name'], 'at': now})
        store.write('status.json', {'at': now, 'wait': wait, 'next': now + wait, 'since': self.since, 'pid': os.getpid(),
                                    'version': VERSION, **asdict(seen), **engine.view()})


def _single():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    _single.handle = kernel.CreateMutexW(None, False, f'Global\\{store.NAME}.Daemon')
    return ctypes.get_last_error() != 183


def _self_check(alive):
    """主循环卡死 15 分钟就自己退出，计划任务会重新拉起"""
    previous = time.monotonic()
    while True:
        time.sleep(30)
        now = time.monotonic()
        if now - previous < 120 and now - alive[0] > 900:       # 前一个条件排除电脑刚从睡眠醒来
            os._exit(2)
        previous = now


def asleep():
    """这次开机以来一共睡了多少秒。开着“快速启动”时，关机再开机在系统看来也是睡了一觉"""
    awake = ctypes.c_ulonglong()
    ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(awake))
    return time.monotonic() - awake.value / 1e7


def daemon():
    if not _single():
        return
    store.prepare()
    engine = Engine(real_actions(), store.log)
    engine.quiet_until = time.monotonic() + max(0, psutil.boot_time() + 180 - time.time())      # 刚开机，等 UU 自己启动
    store.log('info', '电脑已开机，守护开始工作' if time.time() - psutil.boot_time() < 300 else '守护开始工作')
    recorder, alive = Recorder(), [time.monotonic()]
    threading.Thread(target=_self_check, args=(alive,), daemon=True).start()
    due = tun_due = 0
    cfg = stamp = trouble = None
    naps = asleep()

    def woke():
        nonlocal naps, recorder, due
        slept = asleep() - naps
        if slept < 60:
            return False
        naps += slept
        store.log('info', f'电脑睡眠或关机了 {span(slept)}，这段时间连不上')
        engine.woke()
        recorder, due = Recorder(), 0
        return True

    store.command()                             # 上一次没取走的命令作废
    while True:
        try:
            woke()
            order = store.command()
            if order == 'quit':                 # 要关掉或换新版本。手上的修复做完才会走到这里，不会把 UU 停在半路
                return
            if order == 'cancel':
                engine.cancel('手动取消')
            try:
                changed = (store.DATA / 'config.json').stat().st_mtime_ns
            except OSError:
                changed = None
            if cfg is None or changed != stamp:             # 界面改了设置，马上按新的检查一次
                cfg, stamp, due = store.config(), changed, 0
            if cfg['tun'] and time.monotonic() >= tun_due:
                tun_due = time.monotonic() + 10
                on = tun.state(cfg['clash'])
                if on is False:
                    engine.tun_on = False
                elif on and engine.tun_on is False:
                    due = 0                     # 刚打开 TUN，立刻检查一次
            if order or time.monotonic() >= due:
                seen = look(cfg, store.login())
                if woke():                      # 查到一半睡着了，结果不能算数
                    continue
                wait = engine.step(seen, cfg)
                recorder.save(seen, engine, wait)
                due = time.monotonic() + wait
                trouble = None
        except Exception as error:              # 守护不能因为任何意外停下
            if trouble != repr(error):
                trouble = repr(error)
                store.log('bad', f'守护内部出错，30 秒后重试：{type(error).__name__}')
            due = time.monotonic() + 30
        alive[0] = time.monotonic()
        time.sleep(1)


if __name__ == '__main__':
    session = ctypes.c_ulong(1)
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    if session.value == 0:                      # 计划任务启动的都在 0 号会话，用户双击的不在
        daemon()
    else:
        input('这是在后台运行的守护程序，不用手动打开。请打开 RemoteGuard.exe。按回车关闭')
