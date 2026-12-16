"""RemoteGuard 的界面，也负责开关后台守护。守护本身在 guard.py，由计划任务启动，不需要登录 Windows。"""
import contextlib, ctypes, os, sys, tempfile, threading, time
from ctypes import wintypes
from pathlib import Path

import psutil

import guard, store, tun, uu, windows

HERE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
TITLE = store.NAME
DAEMON = 'RemoteGuard-daemon.exe'
BACK = {True: ('#13171C', 0x1C1713), False: ('#F3F5F7', 0xF7F5F3)}      # 深色、浅色的底色，第二个是 Windows 要的 BGR
user32 = ctypes.windll.user32
user32.ShowWindow.argtypes, user32.SetForegroundWindow.argtypes = [ctypes.c_void_p, ctypes.c_int], [ctypes.c_void_p]


def own_command(daemon=False):
    """怎么启动界面或守护：(程序, 参数, 工作目录)。
    守护是单独的程序：它在后台出错时不能弹窗，弹了没人看得见，会一直卡在那里，也不会被重新拉起"""
    name = '' if store.NAME == 'RemoteGuard' else f'--name {store.NAME}'
    if getattr(sys, 'frozen', False):
        folder = Path(sys.executable).parent
        return str(folder / DAEMON if daemon else sys.executable), name, str(folder)
    folder = Path(__file__).resolve().parent
    return str(Path(sys.executable).with_name('pythonw.exe')), f'"{folder / ("guard.py" if daemon else "app.py")}" {name}'.strip(), str(folder)


def alive(status):
    """守护还在跑吗"""
    try:
        return time.time() - status['at'] < status['wait'] + 180 and psutil.Process(status['pid']).create_time() <= status['at'] + 5
    except (KeyError, TypeError, psutil.Error):
        return False


def older(version):
    """后台跑着的是不是比这一份旧"""
    try:
        return [int(n) for n in version.split('.')] < [int(n) for n in guard.VERSION.split('.')]
    except (AttributeError, ValueError):
        return False


def pause_guard():
    """让守护停下，先不删。正在倒计时的重启一起取消。返回原来有没有开守护"""
    status = store.read('status.json', {})
    on = windows.pause()                        # 先停用，免得刚停下又被定时拉起来
    if alive(status):
        store.command('quit')                   # 它可能正在重启 UU，等它做完，不然 UU 会停在半路
        windows.wait(lambda: not alive(status) or store.read('command') is None, 90)
        windows.wait(lambda: not alive(status), 5)
    windows.end()
    if not windows.wait(lambda: not alive(status), 5):
        with contextlib.suppress(psutil.Error):
            psutil.Process(status['pid']).kill()
    if status.get('reboot_at'):
        windows.cancel_reboot()
    return on


def stop_guard():
    """关掉守护，开机也不再启动"""
    pause_guard()
    windows.uninstall()


def start_guard():
    """让守护用现在这一份程序运行。旧的先停干净，所以换版本、换位置也用它。返回出错说明，空字符串表示成功"""
    program, arguments, folder = own_command(daemon=True)
    if Path(tempfile.gettempdir()).resolve() in Path(folder).resolve().parents:
        return '现在是从临时文件夹打开的，请先把压缩包完整解压到固定的位置，再开启守护'
    store.prepare()
    pause_guard()
    started = time.time()
    if not windows.install(program, arguments, folder, store.DATA):
        return '守护没有开启成功，可能被安全软件拦住了'
    if not windows.wait(lambda: store.read('status.json', {}).get('at', 0) >= started - 1, 40):
        return '守护已经设好，但还没有开始工作，请看看安全软件有没有拦截'
    return ''


class Api:
    """界面能调用的全部功能。状态每秒取一次，改动立即写进配置，守护会马上读到。"""

    def __init__(self):
        self._login = {'step': ''}      # 空 / absent / loading / waiting / scanned / error
        self._round = 0                 # 每次重新扫码加一，让旧的扫码线程自己退出
        self._devices = []
        self._seen, self._seen_at = None, 0
        self._peeking = False
        self._busy = ''                 # 正在开启 / 关闭守护
        self._handle = None             # 窗口句柄，改标题栏颜色用
        threading.Thread(target=self._begin, daemon=True).start()

    # ---------- 看 ----------

    def state(self):
        cfg, now = store.config(), time.time()
        status = store.read('status.json', {})
        running = alive(status)
        if running:
            self._seen = None
        elif (cfg['target'] or self._devices) and not self._peeking and now - self._seen_at > (60 if cfg['target'] else 10):
            self._peeking = True
            threading.Thread(target=self._peek, args=(cfg,), daemon=True).start()
        return {
            'now': now, 'guard': running, 'busy': self._busy, 'version': guard.VERSION,
            'status': status if running else self._seen,
            'ended': 0 if running else status.get('at', 0),
            'cfg': {k: v for k, v in cfg.items() if k != 'target'}, 'bound': bool(cfg['target']),
            'login': self._login, 'devices': self._devices,
            'events': store.tail('events.jsonl', 80)[::-1], 'history': store.tail('history.jsonl', 500),
            'last_session': store.read('session.json'),
        }

    def _peek(self, cfg):
        """守护没开时，界面自己看一眼，只看不动手；还没认出本机时，看看现在能不能认出来"""
        try:
            if cfg['target']:
                seen = guard.look(cfg, store.login())
                kind = guard.judge(seen)
                self._seen = {**guard.asdict(seen), 'kind': None if kind == 'ok' else kind, 'at': time.time()}
            else:
                self._bind()
        except Exception:
            self._seen = None
        self._seen_at, self._peeking = time.time(), False

    def programs(self):
        """正在运行的、占用明显的程序名，供"在跑时不重启"选择"""
        me, found = psutil.Process().username(), {}
        for p in psutil.process_iter(['name', 'username', 'cpu_times']):
            info = p.info
            if info['username'] == me and info['cpu_times'] and info['name'] and info['name'].lower().endswith('.exe'):
                found[info['name']] = found.get(info['name'], 0) + info['cpu_times'].user
        skip = {'explorer.exe', 'msedgewebview2.exe', 'remoteguard.exe', DAEMON.lower(), 'searchhost.exe', 'svchost.exe'}
        return [n for n, _ in sorted(found.items(), key=lambda x: -x[1]) if n.lower() not in skip][:12]

    # ---------- 改 ----------

    def set(self, key, value):
        """改一项设置，返回出错说明；空字符串表示成功"""
        if key not in ('interval', 'fix_net', 'fix_uu', 'reboot', 'reboot_after', 'reboot_max', 'keep', 'tun'):
            return '不认识的设置'
        changes = {key: value}
        if key == 'tun' and value:
            changes['clash'] = tun.default_config()
            if tun.state(changes['clash']) is None:
                return '没有连上 Clash Verge，请先打开它'
        return '' if store.update(**changes) else '设置没有保存成功，请检查磁盘空间'

    def check(self):
        self._seen_at = 0
        store.command('check')

    def cancel(self):
        windows.cancel_reboot()         # 先直接取消，守护万一没响应也不会重启
        store.command('cancel')

    def theme(self, dark):
        """系统切换深浅色时，标题栏跟着变"""
        if self._handle:
            for attribute, value in ((20, int(dark)), (35, BACK[bool(dark)][1])):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(self._handle), attribute, ctypes.byref(ctypes.c_int(value)), 4)

    def guard(self, on):
        if not self._busy:
            self._busy = 'on' if on else 'off'
            threading.Thread(target=self._switch, args=(on,), daemon=True).start()

    def _switch(self, on):
        self._busy = 'on' if on else 'off'
        try:
            if on:
                problem = start_guard()
                if problem:
                    store.log('bad', problem)
            else:
                stop_guard()
                store.log('info', '守护已关闭')
                self._seen_at = 0
        except OSError:
            store.log('bad', '守护设置没有成功')
        finally:
            self._busy = ''

    def open_folder(self):
        os.startfile(store.DATA)

    # ---------- 登录和认出本机 ----------

    def _begin(self):
        if not store.config()['target'] and windows.service() == 'missing':
            self._login = {'step': 'absent'}    # 新电脑上还没装 UU，等装好再继续
            while windows.service() == 'missing':
                time.sleep(3)
            self._login = {'step': ''}
        if store.login():
            self._bind()                # 每次打开都核对一遍：电脑可能改了名，重装 UU 后 ID 也会变
        else:
            self.login()
        path = windows.installed()
        if path and (not Path(path.lower().split('.exe')[0].strip('"') + '.exe').exists()
                     or older(store.read('status.json', {}).get('version'))):
            self._switch(True)          # 程序换了位置或升级了，让守护也用这一份

    def login(self):
        self._round += 1
        self._login = {'step': 'loading'}
        threading.Thread(target=self._scan, args=(self._round,), daemon=True).start()

    def cancel_login(self):
        self._round += 1
        self._login = {'step': ''}

    def _scan(self, mine):
        import segno
        scan = uu.QrLogin(store.login())
        try:
            for _ in range(10):
                image = segno.make(scan.new_code(), error='m').svg_inline(scale=5, border=0, omitsize=True)
                step = 'waiting'
                while self._round == mine and step in ('waiting', 'scanned'):
                    self._login = {'step': step, 'qr': image}
                    step = scan.poll()
                if self._round != mine:
                    return
                if step == 'done':
                    store.save_login(scan.cred)
                    store.log('info', '已登录 UU')
                    self._login = {'step': ''}
                    self._bind()
                    return self.check()
            text = '二维码已过期'
        except uu.Unreachable:
            text = '连不上 UU 的服务器，请检查网络'
        except (uu.Expired, LookupError, TypeError, ValueError):
            text = '这次登录没有成功'
        if self._round == mine:
            self._login = {'step': 'error', 'text': text}

    def _bind(self):
        """自动认出这台电脑；认不出就列出来让用户选"""
        current, rows = store.config()['target'], None
        while rows is None:
            try:
                rows = uu.devices(store.login())
            except uu.Expired:
                return self.login()
            except uu.Unreachable:
                if current:
                    return
                time.sleep(5)           # 第一次用时正好没网，就等到有网为止
        local, own = windows.local_ids(), store.login().get('device_id')
        rows = [d for d in rows if d['id'] != own]      # 扫码登录时会登记一个自己用的设备，不是电脑
        if not rows:
            self._login = {'step': 'error', 'text': '这个账号里没有电脑，请用这台电脑上登录的 UU 账号扫码'}
            return
        mine = [d for d in rows if d['id'] in local] or [d for d in rows if d['id'] == current]
        if len(mine) == 1:
            if (mine[0]['id'], mine[0]['name']) != (current, store.config()['name']):
                store.update(target=mine[0]['id'], name=mine[0]['name'])
            self._devices = []
        else:
            self._devices = [{'id': d['id'], 'name': d['name'], 'online': d['online']} for d in rows]

    def bind(self, device_id):
        name = next((d['name'] for d in self._devices if d['id'] == device_id), '')
        if name:
            store.update(target=device_id, name=name)
            self._devices, self._seen_at = [], 0


def system_dark():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as key:
            return not winreg.QueryValueEx(key, 'AppsUseLightTheme')[0]
    except OSError:
        return False


def unblock():
    """从网上下载的压缩包，解压后每个文件都带着"来自网络"的标记：.NET 会拒绝加载，每次打开也都会再问一遍。用户已经同意运行了，就去掉它"""
    for file in (*HERE.rglob('*.dll'), *HERE.parent.glob('RemoteGuard*.exe')):
        with contextlib.suppress(OSError):
            os.remove(f'{file}:Zone.Identifier')


def has_webview2():
    """界面要用微软的 WebView2，Windows 11 和更新过的 Windows 10 都自带"""
    import winreg
    client = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    for root, path in ((winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\WOW6432Node\\'), (winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\'), (winreg.HKEY_CURRENT_USER, 'SOFTWARE\\')):
        with contextlib.suppress(OSError), winreg.OpenKey(root, path + client) as key:
            if winreg.QueryValueEx(key, 'pv')[0] not in ('', '0.0.0.0'):
                return True
    return False


def own_window():
    """已经开着的程序窗口。资源管理器打开同名文件夹时标题也一样，所以还要看窗口类型"""
    found, text = [], ctypes.create_unicode_buffer(80)

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(handle, _):
        handle = ctypes.c_void_p(handle)
        user32.GetWindowTextW(handle, text, 80)
        if text.value == TITLE and user32.GetClassNameW(handle, text, 80) and text.value.startswith('WindowsForms'):
            found.append(handle.value)
        return True
    user32.EnumWindows(each, None)
    return found[0] if found else None


def middle(width, height):
    """窗口放在屏幕中间，放不下就缩小一点。界面库自己的居中不起作用，小屏幕上会有一截在屏幕外面"""
    area, scale = wintypes.RECT(), user32.GetDpiForSystem() / 96
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(area), 0)       # 任务栏以外的地方
    left, top, right, bottom = (n / scale for n in (area.left, area.top, area.right, area.bottom))
    width, height = min(width, right - left), min(height, bottom - top)
    return {'x': int((left + right - width) / 2), 'y': int((top + bottom - height) / 2), 'width': int(width), 'height': int(height)}


def open_window():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW(None, False, f'Local\\{store.NAME}.Window')
    if ctypes.get_last_error() == 183:                  # 已经开着一个窗口，把它叫到前面
        handle = own_window()
        user32.ShowWindow(handle, 9)
        user32.SetForegroundWindow(handle)
        return
    if not has_webview2():
        if user32.MessageBoxW(None, '这台电脑缺少微软的 WebView2，界面打不开。\n\n要打开微软官网的下载页面吗？装好后重新打开 RemoteGuard 就行。', TITLE, 0x44) == 6:
            os.startfile('https://developer.microsoft.com/zh-cn/microsoft-edge/webview2/')
        return
    unblock()
    import webview
    store.prepare()
    api, dark = Api(), system_dark()
    window = webview.create_window(TITLE, html=(HERE / 'ui.html').read_text('utf8'), js_api=api, **middle(900, 620),
                                   min_size=(760, 560), background_color=BACK[dark][0])

    def shown():
        api._handle = window.native.Handle.ToInt64()
        api.theme(dark)                                 # 标题栏和界面同色，看起来是一整块
    window.events.shown += shown
    webview.start(gui='edgechromium')


def for_installer(job):
    """安装程序在后台调用的三件事，返回值就是退出码"""
    if job == '--pause':                                # 换文件之前：先让守护停下。3 表示原来开着
        return 3 if pause_guard() else 0
    if job == '--resume':                               # 换完之后：守护改用新装的这一份
        return 4 if start_guard() else 0
    if own_command()[2].lower() + '\\' in windows.installed().lower():      # 卸载之前：守护用的是这一份才关，别处的绿色版不管
        stop_guard()
    return 0


def main():
    if not ctypes.windll.shell32.IsUserAnAdmin():       # 重启服务、注册开机守护都需要管理员
        program, arguments, folder = own_command()
        ctypes.windll.shell32.ShellExecuteW(None, 'runas', program, arguments, folder, 1)
        return
    job = next((a for a in sys.argv if a in ('--pause', '--resume', '--remove')), None)
    if not job:
        return open_window()
    try:
        return for_installer(job)
    except Exception as error:                          # 不能弹出错窗口：没人知道它是哪来的，安装程序也会一直等着
        store.log('bad', f'安装程序切换守护时出错：{error}')
        return 5


if __name__ == '__main__':
    sys.exit(main())
