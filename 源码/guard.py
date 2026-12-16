"""判断 UU 能不能连上、连不上时怎么恢复，以及后台守护的主循环。

恢复顺序：修复网络 → 重启 UU → 重启电脑（默认关闭）。每步之后都重新检查，恢复就停。
修复网络又分几步：刷新 DNS → 重开 Clash 的 TUN（内核卡住就结束它）→ 重启网卡 → 关掉 TUN。
断网或平台说离线满设定的时间，就重启电脑；重启次数记在本机，一次断开最多重启设定的次数。
拿不准的时候一律不动手。
"""
import collections, ctypes, math, os, threading, time
from dataclasses import asdict, dataclass
from types import SimpleNamespace

import psutil

import store, tun, uu, windows

VERSION = '2.3.0'
CONFIRM = {'net': 15, 'offline': 30, 'host': 90}    # 异常持续这么多秒才动手。UU 停了可能是它在自己更新，多等一会儿
RETRY = 600                                         # 同一种修复至少隔 10 分钟，试过 3 次后放慢到每小时一次
SETTLE = 30                                         # 修网络的每一步做完，等这么久再看有没有用
CARDS = 2                                           # 一次断网最多重启两次网卡，重启多了网络反而更乱
COUNTDOWN = 60                                      # 重启电脑前的倒计时
CALM = 3600                                         # 恢复后稳定这么久，自动重启的次数清零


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


def cut(s):
    """确定连不上：断网，或者网是好的、平台明确说离线。只有这两种情况会重启电脑"""
    return s.net == 'down' or (s.net == 'ok' and s.cloud == 'offline')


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
        self.cut_at = 0             # 从什么时候起确定连不上（断网，或网好着平台却说离线），重启电脑按这个算
        self.act_at = 0             # 在这之前先等着复查
        self.quiet_until = 0        # 在这之前只看不动手（刚开机、网刚恢复）
        self.last = {'net': -math.inf, 'uu': -math.inf}
        self.tries = {'net': 0, 'uu': 0}        # 这次异常里各修过几轮
        self.steps = []             # 这一轮修网络还剩哪几步
        self.cards = 0              # 这次断网重启过几次网卡
        self.fixed = ''             # 刚做完哪种修复，等着看有没有用
        self.good = 0               # 连着几次检查都正常
        self.fine_at = 0            # 这次恢复正常是从什么时候开始的
        self.calm = False           # 已经稳定够久，重启次数清零过了
        self.reboot_at = 0
        self.record_before = None   # 发出重启前的记录，取消时还原
        self.said = set()
        self.tun_on, self.tun_until = None, 0

    def step(self, s, cfg):
        """根据这次看到的情况行动，返回过几秒再检查"""
        now, kind = self.clock(), judge(s)
        self._watch_tun(s.tun, now)
        if kind == 'ok':
            return self._fine(cfg, now)
        self.good, self.calm = 0, False
        if kind != self.kind:
            self._enter(kind, now)
        if not (self.fixed and now < self.act_at):      # 刚修完，连接还在恢复，先不下结论
            self._once(describe(kind, s), 'info' if kind == 'unknown' else 'bad')
        if cut(s):
            self.cut_at = self.cut_at or now
        elif s.net == 'portal':
            self.cut_at = 0
        if self.reboot_at:
            return self._countdown(s, cfg, now)
        soon = min(cfg['interval'], 60)
        if kind in ('missing', 'unknown'):
            return soon                         # 说不准就只看着
        pause = max(self.act_at, self.quiet_until) - now
        if pause > 0:
            return min(soon, 15, max(1, math.ceil(pause)))      # 等待时看勤一点，恢复了马上知道
        if cfg['tun'] and s.tun and now < self.tun_until and kind != 'host':
            self.tun_until = 0
            done = self.act.tun_off()
            self.log('act', '刚开启的 TUN 让电脑断开了，已自动关闭它' if done else '刚开启的 TUN 让电脑断开了，但没能关闭它')
            return self._settle(15, '关闭 TUN' if done else '')
        if kind == 'net':
            return self._fix_net(s, cfg, now)
        self._still('没有恢复')
        return self._fix_uu(s, cfg, now, soon)

    def woke(self):
        """电脑刚睡醒：睡着的时间不算离线，先给网络和 UU 两分钟恢复"""
        now = self.clock()
        self.cancel('电脑刚睡醒')
        self.began, self.cut_at, self.quiet_until = now, 0, max(self.quiet_until, now + 120)

    # ---------- 状态变化 ----------

    def _enter(self, kind, now):
        if self.kind == 'net':                  # 网刚恢复，先给 UU 两分钟自己连回来
            self.quiet_until = max(self.quiet_until, now + 120)
        if self.kind in (None, 'unknown', 'missing'):
            self.began, self.tries, self.cards = now, {'net': 0, 'uu': 0}, 0
            self.said.clear()
        self.kind, self.steps = kind, []
        if kind == 'offline' and self.fixed == '重启 UU' and now < self.act_at:
            return                              # UU 刚启动，平台还没更新，接着等
        self.fixed, self.act_at = '', now + CONFIRM.get(kind, 0)

    def _fine(self, cfg, now):
        if self.reboot_at:
            self.cancel('已恢复在线')
        if self.kind in CONFIRM:
            self.log('ok', f'已恢复在线，中断了 {span(now - self.began)}')
        self.kind, self.cut_at, self.fixed, self.steps = None, 0, '', []
        if not self.good:
            self.fine_at = now
        self.good += 1
        if self.good == 2:
            self._forget()                      # 这次断开结束了，取消过重启也不再算数
        if not self.calm and now - self.fine_at >= CALM:
            self.calm = True
            self._forget(count=True)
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

    def _still(self, how):
        """刚才的修复等够了时间还是没用，记一笔"""
        if self.fixed:
            self.log('bad', f"{self.fixed}{' ' if self.fixed[-1].isascii() else ''}后还是{how}")
            self.fixed = ''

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

    # ---------- 修网络：一轮分几步，每步之后等一会儿再看，好了就停 ----------

    @staticmethod
    def _plan(cfg):
        return [name for name, on in (('dns', cfg['fix_net']), ('clash', cfg['tun']), ('card', cfg['fix_net']), ('tun', cfg['tun'])) if on]

    def _fix_net(self, s, cfg, now):
        if s.net == 'down':
            plan = self._plan(cfg)
            self.steps = [name for name in self.steps if name in plan]     # 中途关掉了哪个开关，那几步就不做了
            if plan and not self.steps and self._due('net', now):
                self.steps = plan
            while self.steps:
                wait = getattr(self, '_net_' + self.steps.pop(0))(s)
                if wait:
                    return wait
        else:
            self.steps = []                     # 要登录认证的网络修不了，等人处理
        self._still('上不了网')
        soon = min(cfg['interval'], 30)
        return self._fix_pc(s, cfg, now, soon) if s.net == 'down' else soon

    def _net_dns(self, s):
        ok, what = self.act.refresh_network()
        self.log('act', f'修复网络：{what}' + ('' if ok else '。没有完全成功'))
        return self._settle(SETTLE, '修复网络')

    def _net_clash(self, s):
        if s.tun:                               # Clash 还回话：TUN 关掉再打开，让它重新找出口网卡、重建路由
            done = self.act.tun_restart()
            self.log('act' if done else 'bad', '修复网络：把 Clash 的 TUN 关掉又重新打开了' if done else '修复网络：Clash 的 TUN 关掉后没能重新打开')
            return self._settle(SETTLE, '修复网络')
        if s.tun is None and self.act.clash_stuck():    # 内核和 TUN 网卡都在，就是不回话
            done = self.act.kill_clash()
            self.log('act' if done else 'bad', '修复网络：Clash 的内核没有响应，已强制结束它' if done else '修复网络：Clash 的内核没有响应，也没能结束它')
            return self._settle(SETTLE, '修复网络')
        return 0

    def _net_card(self, s):
        if self.cards >= CARDS:
            return 0
        ok, what = self.act.restart_cards()
        if not what:                            # 碰得到路由器，问题在外面
            return 0
        self.cards += 1
        self.log('act', f'修复网络：{what}' + ('' if ok else '。没有完全成功'))
        return self._settle(SETTLE, '修复网络')

    def _net_tun(self, s):
        if not s.tun:
            return 0
        done = self.act.tun_off()
        self.log('act' if done else 'bad', '修复网络：已关闭 Clash 的 TUN，电脑先直接上网' if done else '修复网络：想关闭 Clash 的 TUN，但没有成功')
        return self._settle(SETTLE, '修复网络')

    # ---------- 重启 UU、重启电脑 ----------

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
        """确定连不上满设定的时间，就重启电脑。网是好的要先重启过 UU，断网要先修过一轮网络。
        每次重启都先记在本机，重启后接着数；一次断开最多重启 reboot_max 次"""
        if not cfg['reboot'] or not cut(s) or not self.cut_at:
            return soon
        if s.net == 'ok' and cfg['fix_uu'] and not self.tries['uu']:
            return soon
        if s.net == 'down' and self._plan(cfg) and not self.tries['net']:
            return soon
        if now - self.cut_at < cfg['reboot_after'] * 60:
            return soon
        record = self._record()
        if record is None:
            self._once('重启记录读不出来，为防止反复重启，先不重启电脑')
            return soon
        if record['held']:
            self._once('这次断开时取消过重启，先不再重启电脑')
            return soon
        if record['count'] >= cfg['reboot_max']:
            self._once(f"已经自动重启了 {record['count']} 次，不再重启电脑")
            return soon
        name = self.act.busy(cfg['keep'])
        if name:
            self._once(f'{name} 正在运行，先不重启电脑')
            return soon
        self.record_before, count = record, record['count'] + 1
        if not store.write('reboot.json', {'count': count, 't': time.time(), 'held': False}):
            self._once('存不下重启记录，为防止反复重启，先不重启电脑')
            return soon
        if not self.act.reboot(COUNTDOWN):
            self._once('Windows 拒绝了重启请求', 'bad')
            self._undo()
            return soon
        self.reboot_at = self.clock() + COUNTDOWN
        self.log('act', f"{'断网' if s.net == 'down' else '离线'} {span(now - self.cut_at)}还没恢复，{COUNTDOWN} 秒后重启电脑"
                        f"（第 {count} 次，最多 {cfg['reboot_max']} 次）")
        return 5

    def _countdown(self, s, cfg, now):
        if now > self.reboot_at + 180:
            self.reboot_at = 0
            self.cut_at = now                   # 从现在重新计时，到时候还没恢复再试，这次也算一次
            self.log('bad', '电脑没有按计划重启')
            return min(cfg['interval'], 60)
        if not cfg['reboot']:
            self.cancel('重启开关已关闭')
        elif not cut(s):
            self.cancel('情况有变化')
        else:
            name = self.act.busy(cfg['keep'])
            if name:
                self.cancel(f'{name} 正在运行')
        return 5

    def cancel(self, reason, hold=False):
        """取消倒计时，这次不算一次重启。hold=True（手动取消）时，这次断开期间不再重启电脑"""
        if not self.reboot_at:
            return
        self.act.cancel_reboot()
        self.reboot_at = 0
        self._undo(hold)
        self.log('info', f'已取消重启电脑：{reason}')

    # ---------- 重启记录：防止反复重启 ----------

    def _record(self):
        """{'count': 这次断开自动重启了几次, 't': 最近一次的时间, 'held': 这次断开取消过}。
        没有记录算 0 次；记录坏了返回 None，按不能重启处理"""
        if not (store.DATA / 'reboot.json').exists():
            return {'count': 0, 't': 0, 'held': False}
        record = store.read('reboot.json', {})
        if 'count' not in record and 'latched' in record:          # 2.2 及以前的格式
            record = {'count': int(record['latched'] is True), 't': record.get('t', 0), 'held': False}
        if type(record.get('count')) is int and type(record.get('held')) is bool and type(record.get('t')) in (int, float):
            return record
        return None

    def _undo(self, held=False):
        """重启没有发生：次数还原。held 表示这次断开期间不再重启"""
        store.write('reboot.json', {**(self.record_before or {'count': 0, 't': 0}), 'held': held})

    def _forget(self, count=False):
        """恢复了：取消过重启不再算数。count=True 时（已经稳定一小时）次数也清零，记录坏了也换成新的"""
        if not (store.DATA / 'reboot.json').exists():
            return
        record = self._record()
        if record is None:
            if count:
                store.write('reboot.json', {'count': 0, 't': 0, 'held': False})
        elif count and record['count']:
            self.log('info', f'已经稳定 {span(CALM)}，自动重启的次数重新算')
            store.write('reboot.json', {**record, 'count': 0, 'held': False})
        elif record['held']:
            store.write('reboot.json', {**record, 'held': False})

    def view(self):
        """给界面看的进度，时间换算成时间戳"""
        shift = time.time() - self.clock()
        at = lambda t: round(t + shift) if t and math.isfinite(t) else 0
        record = self._record()
        return {'kind': self.kind, 'began': at(self.began) if self.kind else 0, 'tries': self.tries if self.kind else {'net': 0, 'uu': 0},
                'wait_until': at(max(self.act_at, self.quiet_until)), 'cut_at': at(self.cut_at), 'reboot_at': at(self.reboot_at),
                'reboots': record and record['count'], 'held': bool(record and record['held'])}


# ---------- 后台守护 ----------

def real_actions():
    clash = lambda: store.config()['clash']
    return SimpleNamespace(
        refresh_network=windows.refresh_network, restart_cards=windows.restart_cards, restart_uu=windows.restart_uu,
        streaming=windows.streaming, busy=windows.busy, reboot=windows.reboot, cancel_reboot=windows.cancel_reboot,
        tun_off=lambda: tun.turn_off(clash()), tun_restart=lambda: tun.restart(clash()),
        clash_stuck=lambda: windows.clash_stuck(tun.device(clash())), kill_clash=windows.kill_clash)


class Watch:
    """网卡一有变化就记一笔：有线断开、Wi-Fi 连上了哪个网络。查断网原因时不用再翻系统日志"""

    def __init__(self, log, clock=time.monotonic):
        self.log, self.clock = log, clock
        self.cards, self.listed = {}, -math.inf     # 实体网卡 {名字: 是不是无线}，每小时重新列一次
        self.last = None
        self.said = collections.deque()             # 最近 10 分钟记过的时间，记太多就先停
        self.muted = False

    def check(self):
        now = self.clock()
        if now - self.listed > 3600:
            self.cards, self.listed = windows.cards(), now
        stats = psutil.net_if_stats()
        seen = {name: stats[name].isup for name in self.cards if name in stats}
        if self.last is not None:
            for name, up in seen.items():
                if name in self.last and up != self.last[name]:
                    self._say(name, up, now)
        self.last = seen

    def _say(self, name, up, now):
        while self.said and now - self.said[0] > 600:
            self.said.popleft()
        if len(self.said) >= 8:
            if not self.muted:
                self.muted = True
                self.log('info', '网卡状态变化太频繁，先不逐条记录')
            return
        self.said.append(now)
        self.muted = False
        if self.cards[name]:
            wifi = windows.ssid(name) if up else ''
            text = f'Wi-Fi 连上了「{wifi}」' if wifi else 'Wi-Fi 连上了' if up else 'Wi-Fi 断开了'
        else:
            text = '有线网连上了' if up else '有线网断开了'
        self.log('info', f'{text}（{name}）')

    def run(self):
        """地址表一变就看一眼，平时每 30 秒也看一眼"""
        changed = threading.Event()

        def notify():
            while not ctypes.windll.iphlpapi.NotifyAddrChange(None, None):     # 出错就只靠每 30 秒看一眼
                changed.set()

        threading.Thread(target=notify, daemon=True).start()
        while True:
            try:
                self.check()
            except Exception:
                pass                            # 只是记录，出错也不能影响守护
            changed.wait(30)
            changed.clear()
            time.sleep(1)                       # 变化往往是一连串，等它稳定再看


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
    booted = psutil.boot_time()
    engine.quiet_until = time.monotonic() + max(0, booted + 180 - time.time())      # 刚开机，等 UU 自己启动
    record = store.read('reboot.json', {})
    if (type(record.get('count')) is int and record['count'] > 0 and type(record.get('t')) in (int, float)
            and 0 < booted - record['t'] < 600 and time.time() - booted < 900):     # 守护在开机后自己又重启的，不算
        store.log('info', f"自动重启完成（第 {record['count']} 次），守护开始工作")
    else:
        store.log('info', '电脑已开机，守护开始工作' if time.time() - booted < 300 else '守护开始工作')
    recorder, alive = Recorder(), [time.monotonic()]
    threading.Thread(target=_self_check, args=(alive,), daemon=True).start()
    threading.Thread(target=Watch(store.log).run, daemon=True).start()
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
                engine.cancel('手动取消', hold=True)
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
