"""界面后台的测试：认出本机、登录、开关守护、安装程序要用的入口。全部用假的，不碰系统。"""
import os, tempfile, unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ['REMOTEGUARD_DATA'] = os.path.join(tempfile.gettempdir(), 'remoteguard-test')      # 保险：漏了替换也不会碰到真数据
import app, store, uu, windows

PC = {'id': 'pc', 'name': '台式机', 'online': True, 'session': None, 'updating': False}
LAPTOP = {**PC, 'id': 'laptop', 'name': '笔记本'}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.answers, self.ran = [[LAPTOP, PC]], []
        self.local, self.registered = {'pc'}, ''
        def devices(cred):
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        for target, name, value in (
            (store, 'DATA', store.Path(folder.name)), (store, 'prepare', lambda: self.ran.append('建文件夹')), (uu, 'devices', devices), (windows, 'local_ids', lambda: self.local),
            (windows, 'installed', lambda *a: self.registered), (windows, 'cancel_reboot', lambda: self.ran.append('取消重启')),
            (windows, 'pause', lambda *a: self.ran.append('停下') or bool(self.registered)), (windows, 'end', lambda *a: True),
            (windows, 'uninstall', lambda *a: self.ran.append('删除')), (windows, 'install', lambda *a: self.ran.append('注册') or store.write('status.json', {'at': app.time.time()})),
            (windows, 'service', lambda: 'running'),
            (app, 'tempfile', SimpleNamespace(gettempdir=lambda: r'C:\临时')),      # 源码本身放在临时文件夹里时，测试也要能过
            (windows, 'wait', lambda condition, seconds: condition()), (app.time, 'sleep', lambda s: None),
            (app.threading, 'Thread', lambda **k: type('T', (), {'start': lambda self: None})()),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.api = app.Api()

    def bound(self):
        cfg = store.config()
        return cfg['target'], cfg['name']


class Binding(Case):
    def test_finds_this_pc(self):
        self.api._bind()
        self.assertEqual(self.bound(), ('pc', '台式机'))

    def test_no_network_on_first_run(self):
        self.answers = [uu.Unreachable(), uu.Unreachable(), [LAPTOP, PC]]
        self.api._bind()
        self.assertEqual(self.bound(), ('pc', '台式机'))

    def test_renamed_or_reinstalled(self):
        store.update(target='old-id', name='旧名字')
        self.api._bind()
        self.assertEqual(self.bound(), ('pc', '台式机'))

    def test_offline_start_keeps_binding(self):
        store.update(target='pc', name='台式机')
        self.answers = [uu.Unreachable()]
        self.api._bind()
        self.assertEqual(self.bound(), ('pc', '台式机'))

    def test_unknown_pc_asks(self):
        self.local = set()
        self.api._bind()
        self.assertEqual((self.bound()[0], [d['id'] for d in self.api._devices]), ('', ['laptop', 'pc']))
        self.api.bind('pc')
        self.assertEqual(self.bound(), ('pc', '台式机'))

    def test_empty_account(self):
        for rows in ([], [{**PC, 'id': 'me'}]):                             # 只有扫码时登记的那个自己，也算没有电脑
            store.save_login({'device_id': 'me'})
            self.answers = [rows]
            self.api._bind()
            self.assertEqual((self.api._login['step'], self.bound()[0]), ('error', ''))

    def test_recognised_later(self):
        """刚装好 UU 还没登录时认不出来，等它登录了再自动认一次"""
        self.local = set()
        self.api._bind()
        self.local = {'pc'}
        self.api._peek(store.config())
        self.assertEqual((self.bound()[0], self.api._devices), ('pc', []))

    def test_waits_until_uu_is_installed(self):
        seen = []
        services = iter(['missing', 'missing', 'missing', 'running'])
        with patch.object(windows, 'service', lambda: next(services)), patch.object(app.time, 'sleep', lambda s: seen.append(self.api._login['step'])):
            self.api._begin()
        self.assertEqual((set(seen), self.api._login['step']), ({'absent'}, 'loading'))       # 装好后接着让用户扫码

    def test_expired_login_asks_for_scan(self):
        self.answers = [uu.Expired()]
        self.api._bind()
        self.assertEqual(self.api._login['step'], 'loading')


class Scan(Case):
    def scan(self, *steps):
        class Fake:
            def __init__(self, old): self.cred, self.steps, self.codes = {'token': 't'}, list(steps), 0
            def new_code(self): self.codes += 1; return f'https://example.com/{self.codes}'
            def poll(self):
                step = self.steps.pop(0)
                if isinstance(step, Exception):
                    raise step
                return step
        self.api._round = 1
        with patch.object(uu, 'QrLogin', Fake):
            self.api._scan(1)

    def test_success(self):
        self.scan('waiting', 'renew', 'waiting', 'scanned', 'done')
        self.assertEqual((store.login(), self.bound()[0], self.api._login), ({'token': 't'}, 'pc', {'step': ''}))

    def test_errors_can_be_retried(self):
        for error in (uu.Unreachable(), uu.Expired(), KeyError('token'), IndexError(), TypeError()):
            self.scan('waiting', error)
            self.assertEqual((self.api._login['step'], store.login()), ('error', {}))

    def test_cancelled(self):
        self.api._login = {'step': ''}
        self.api._round = 2
        with patch.object(uu, 'QrLogin') as fake:
            fake.return_value.new_code.return_value = 'x'
            self.api._scan(1)
        self.assertEqual(self.api._login, {'step': ''})


class Switch(Case):
    def test_on_and_off(self):
        self.api._switch(True)
        self.assertEqual((self.ran, self.api._busy), (['建文件夹', '停下', '注册'], ''))
        store.write('status.json', {'at': 0, 'wait': 5, 'pid': 0, 'reboot_at': 99})
        self.api._switch(False)
        self.assertEqual(self.ran[3:], ['停下', '取消重启', '删除'])        # 倒计时中关掉守护，重启也要一起取消

    def test_running_guard_is_asked_to_finish_first(self):
        status = {'at': app.time.time(), 'wait': 5, 'pid': os.getpid()}
        store.write('status.json', status)
        told = []
        with patch.object(app, 'alive', lambda s: not told), patch.object(windows, 'wait', lambda condition, seconds: told.append(store.command()) if not told else True):
            app.pause_guard()
        self.assertEqual(told, ['quit'])
        store.write('status.json', {})
        app.stop_guard()                                                    # 没在跑就不留命令，免得下次一启动就退出
        self.assertIsNone(store.command())

    def test_temporary_folder_is_refused(self):
        with patch.object(app, 'own_command', lambda daemon: ('x.exe', '', r'C:\临时\Rar$EXa1')):
            self.assertIn('解压', app.start_guard())
        self.assertEqual(self.ran, [])

    def test_settings(self):
        self.assertEqual(self.api.set('interval', 300), '')
        self.assertEqual(store.config()['interval'], 300)
        self.assertTrue(self.api.set('target', 'x'))                        # 界面不能随便改的项
        with patch.object(app.tun, 'state', lambda c: None):
            self.assertIn('Clash', self.api.set('tun', True))
        self.assertFalse(store.config()['tun'])

    def test_cancel_works_even_if_daemon_is_stuck(self):
        self.api.cancel()
        self.assertEqual((self.ran, store.command()), (['取消重启'], 'cancel'))


class Versions(Case):
    """换位置、换版本时，由谁来守护"""
    def begin(self, version, path=os.sys.executable):
        self.registered, self.ran[:] = path, []
        store.save_login({'token': 't'})
        store.write('status.json', {'version': version})
        self.api._begin()
        return '注册' in self.ran

    def test_newer_takes_over(self):
        self.assertTrue(self.begin('1.9.9'))
        self.assertFalse(self.begin(app.guard.VERSION))
        self.assertFalse(self.begin('99.0.0'))                              # 打开旧版的窗口，不会把守护换回旧版
        self.assertTrue(self.begin(app.guard.VERSION, r'C:\删掉了\RemoteGuard.exe'))

    def main(self, argument):
        with patch.object(app.sys, 'argv', ['RemoteGuard.exe', argument]), patch.object(app.ctypes.windll.shell32, 'IsUserAnAdmin', lambda: 1), patch.object(app, 'open_window') as window:
            code = app.main()
        self.assertFalse(window.called)
        return code

    def test_installer_entries(self):
        self.assertEqual((self.main('--pause'), self.ran), (0, ['停下']))
        self.registered = r'D:\绿色版\RemoteGuard-daemon.exe'
        self.assertEqual(self.main('--pause'), 3)                           # 原来开着
        self.assertEqual(self.main('--resume'), 0)
        with patch.object(windows, 'install', lambda *a: False):
            self.assertEqual(self.main('--resume'), 4)
        self.ran.clear()
        self.assertEqual((self.main('--remove'), self.ran), (0, []))        # 守护用的是别处的绿色版，卸载时不动它
        self.registered = os.path.join(app.own_command()[2], app.DAEMON)
        self.assertEqual((self.main('--remove'), self.ran), (0, ['停下', '删除']))

    def test_installer_never_sees_a_popup(self):
        """这几个入口在后台运行。从没打开过程序也要能用；出错就返回失败，不能弹窗口等人点"""
        self.assertEqual((self.main('--resume'), self.ran), (0, ['建文件夹', '停下', '注册']))
        for argument, broken in (('--pause', 'pause'), ('--resume', 'install'), ('--remove', 'installed')):
            with patch.object(windows, broken, side_effect=OSError('坏了')):
                self.assertEqual(self.main(argument), 5)
        self.assertEqual([r['m'] for r in store.tail('events.jsonl', 9)], ['安装程序切换守护时出错：坏了'] * 3)

    def test_daemon_is_a_separate_program(self):
        """后台出错时不能弹窗，所以守护不和界面用同一个程序"""
        with patch.object(app.sys, 'frozen', True, create=True), patch.object(app.sys, 'executable', r'C:\某处\RemoteGuard.exe'):
            self.assertEqual(app.own_command(daemon=True), (r'C:\某处\RemoteGuard-daemon.exe', '', r'C:\某处'))
            self.assertEqual(app.own_command(), (r'C:\某处\RemoteGuard.exe', '', r'C:\某处'))
        self.assertTrue(app.own_command(daemon=True)[1].strip('"').endswith('guard.py'))

    def test_download_marks_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            files = [app.Path(folder, n) for n in ('RemoteGuard.exe', 'RemoteGuard-daemon.exe', '_internal/a.dll', '_internal/深/b.dll')]
            for file in files:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('x')
                app.Path(f'{file}:Zone.Identifier').write_text('ZoneId=3')
            with patch.object(app, 'HERE', app.Path(folder, '_internal')):
                app.unblock()
                app.unblock()                                               # 没有标记时也不出错
            self.assertEqual([os.path.exists(f'{f}:Zone.Identifier') or f.read_text() for f in files], ['x'] * 4)

    def test_window_is_in_the_middle(self):
        for screen, dpi, expected in (
                ((0, 0, 1920, 1040), 96, (510, 210, 900, 620)), ((0, 0, 1366, 728), 96, (233, 54, 900, 620)),
                ((0, 0, 2560, 1520), 144, (403, 196, 900, 620)),            # 放大到 150%
                ((60, 0, 1024, 768), 96, (92, 74, 900, 620)),               # 任务栏在左边
                ((0, 0, 1366, 718), 120, (96, 0, 900, 574))):               # 高度放不下
            fake = SimpleNamespace(GetDpiForSystem=lambda: dpi, SystemParametersInfoW=lambda a, b, area, c: area._obj.__init__(*screen))
            with patch.object(app, 'user32', fake):
                self.assertEqual(tuple(app.middle(900, 620).values()), expected)

    def test_webview2(self):
        import winreg
        with patch.object(winreg, 'OpenKey', side_effect=OSError):
            self.assertFalse(app.has_webview2())
        for version, expected in (('', False), ('0.0.0.0', False), ('140.0.1.2', True)):
            with patch.object(winreg, 'OpenKey'), patch.object(winreg, 'QueryValueEx', lambda *a: (version, 1)):
                self.assertEqual(app.has_webview2(), expected)


if __name__ == '__main__':
    unittest.main()
