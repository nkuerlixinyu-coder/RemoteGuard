"""恢复流程的测试：假时钟 + 假动作，不会碰真实的网络、UU 和电源。运行：python -m unittest test_guard"""
import _winapi, ctypes, json, os, random, re, stat, subprocess, tempfile, unittest
from types import SimpleNamespace
from unittest.mock import patch

import truststore

os.environ['REMOTEGUARD_DATA'] = os.path.join(tempfile.gettempdir(), 'remoteguard-test')      # 保险：漏了替换也不会碰到真数据
import guard, store, uu, windows
from guard import Look

OK = Look()
OFFLINE = Look(cloud='offline')
NO_HOST = Look(process=False)
STOPPED = Look(service='stopped', process=False, cloud='offline')
CAMPUS_DOWN = Look(cloud='unreachable', net='down', link=False)
PORTAL = Look(cloud='unreachable', net='portal', link=False)
QUERY_DEAD = Look(cloud='unreachable')
EXPIRED = Look(cloud='expired')
EXPIRED_CUT = Look(cloud='expired', link=False)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = patch.object(store, 'DATA', store.Path(self.dir.name)); p.start(); self.addCleanup(p.stop)
        self.prepare = store.prepare
        p = patch.object(store, 'prepare'); p.start(); self.addCleanup(p.stop)     # 测试不改任何文件夹的权限
        self.now = 1000.0
        p = patch.object(guard.time, 'time', lambda: 1_800_000_000 + self.now); p.start(); self.addCleanup(p.stop)
        self.did, self.logs, self.experiment, self.live = [], [], None, False
        self.results = {'net': (True, '刷新 DNS'), 'uu': (True, '')}
        self.act = SimpleNamespace(
            fix_network=lambda: self.do('net', self.results['net']), restart_uu=lambda: self.do('uu', self.results['uu']),
            reboot=lambda s: self.do('reboot', True), cancel_reboot=lambda: self.do('cancel', True),
            tun_off=lambda: self.do('tun_off', True), busy=lambda names: self.experiment, streaming=lambda: self.live)
        self.engine = guard.Engine(self.act, lambda k, m: self.logs.append(m), lambda: self.now)
        self.cfg = dict(store.DEFAULTS, reboot=True)

    def do(self, name, result):
        self.did.append((name, self.now - 1000))
        return result

    def run_for(self, look, minutes):
        """按守护的节奏跑一段时间；look 可以是固定值，也可以是 函数(已过秒数)"""
        begin, end = self.now, self.now + minutes * 60
        while self.now <= end:
            self.now += self.engine.step(look(self.now - begin) if callable(look) else look, self.cfg)
        return [n for n, _ in self.did]

    def at(self, name):
        return [t for n, t in self.did if n == name]


class Recovery(Case):
    def test_healthy_does_nothing(self):
        self.assertEqual(self.run_for(OK, 120), [])
        self.assertEqual(self.logs, [])

    def test_offline_restarts_uu_then_waits_before_reboot(self):
        self.run_for(OFFLINE, 40)
        self.assertEqual(self.at('uu')[0], 30)                              # 连看三次都离线才动手
        self.assertGreaterEqual(self.at('reboot')[0], 30 * 60)
        self.assertEqual(len(self.at('reboot')), 1)

    def test_reboot_is_off_by_default(self):
        self.cfg = dict(store.DEFAULTS)
        self.assertNotIn('reboot', self.run_for(OFFLINE, 600))

    def test_each_step_can_be_switched_off(self):
        self.cfg.update(fix_uu=False, reboot=False)
        self.assertEqual(self.run_for(OFFLINE, 60), [])
        self.cfg.update(fix_net=False)
        self.assertEqual(self.run_for(CAMPUS_DOWN, 60), [])

    def test_stops_as_soon_as_it_recovers(self):
        self.run_for(lambda t: OFFLINE if t < 50 else OK, 60)
        self.assertEqual(self.did, [('uu', 30)])
        self.assertFalse(any('还是没有恢复' in m for m in self.logs))
        self.assertTrue(any('已恢复在线' in m for m in self.logs))

    def test_short_blip_is_ignored(self):
        self.assertEqual(self.run_for(lambda t: OFFLINE if t < 25 else OK, 10), [])

    def test_platform_online_but_process_gone(self):
        self.run_for(NO_HOST, 5)
        self.assertEqual(self.did, [('uu', 90)])

    def test_service_stopped_gives_uu_time_to_update_itself(self):
        self.assertEqual(self.run_for(lambda t: STOPPED if t < 80 else OK, 5), [])

    def test_updating_is_left_alone(self):
        self.assertEqual(self.run_for(Look(service='stopped', process=False, cloud='offline', updating=True), 14), [])

    def test_repairs_are_spaced_out(self):
        self.cfg['reboot'] = False
        self.run_for(OFFLINE, 180)
        gaps = [b - a for a, b in zip(self.at('uu'), self.at('uu')[1:])]
        self.assertTrue(all(g >= 600 for g in gaps[:2]) and all(g >= 3600 for g in gaps[2:]), gaps)

    def test_failed_and_useless_restart_are_told_apart(self):
        self.run_for(OFFLINE, 3)
        self.assertEqual(self.logs, ['平台显示这台电脑离线', '已重启 UU，等它重新上线', '重启 UU 后还是没有恢复'])
        self.logs.clear()
        self.results['uu'] = (False, '服务启动失败')
        self.run_for(OFFLINE, 12)
        self.assertEqual(self.logs, ['重启 UU 没有成功：服务启动失败'])

    def test_platform_lags_behind_after_restart(self):
        """UU 刚拉起来时平台还显示离线，这不是新问题，不该多记一笔"""
        self.run_for(lambda t: STOPPED if t < 95 else OFFLINE if t < 130 else OK, 5)
        self.assertEqual(self.logs, ['UU 服务停了', '已重启 UU，等它重新上线', '已恢复在线，中断了 2 分钟'])

    def test_flapping_does_not_flood_the_log(self):
        looks = [OFFLINE, CAMPUS_DOWN, PORTAL, NO_HOST, Look(cloud='unreachable', link=False)]
        self.run_for(lambda t: looks[int(t / 15) % len(looks)], 600)
        seen = [m for m in self.logs if not m.startswith(('已重启 UU', '修复网络', '重启 UU 后'))]
        self.assertEqual(len(seen), len(set(seen)), seen)

    def test_broken_action_is_not_hammered(self):
        def boom():
            self.did.append(('uu', self.now - 1000))
            raise RuntimeError('意外')
        self.act.restart_uu = boom
        for _ in range(240):                                                # 守护主循环出错后 30 秒重试，共两小时
            try:
                self.engine.step(OFFLINE, self.cfg)
            except RuntimeError:
                pass
            self.now += 30
        self.assertLessEqual(len(self.at('uu')), 5)

    def test_someone_is_connected(self):
        self.live = True
        self.run_for(OFFLINE, 9)
        self.assertEqual(self.did, [])
        self.run_for(OFFLINE, 5)                                            # 最多让 10 分钟，避免误判后永远不修
        self.assertIn('uu', [n for n, _ in self.did])


class Network(Case):
    def test_campus_outage_never_touches_uu_or_pc(self):
        self.assertEqual(set(self.run_for(CAMPUS_DOWN, 300)), {'net'})
        gaps = [b - a for a, b in zip(self.at('net'), self.at('net')[1:])]
        self.assertTrue(all(g >= 600 for g in gaps[:2]) and all(g >= 3600 for g in gaps[2:]), gaps)

    def test_outage_then_portal_is_reported(self):
        self.run_for(lambda t: CAMPUS_DOWN if t < 600 else PORTAL, 20)
        self.assertIn('电脑上不了网', self.logs)
        self.assertIn('网络需要重新登录认证', self.logs)

    def test_portal_cannot_be_fixed(self):
        self.assertEqual(self.run_for(PORTAL, 120), [])
        self.assertIn('网络需要重新登录认证', self.logs)

    def test_uu_gets_time_to_reconnect_after_outage(self):
        self.run_for(lambda t: CAMPUS_DOWN if t < 300 else OFFLINE if t < 400 else OK, 20)
        self.assertNotIn('uu', [n for n, _ in self.did])

    def test_query_failure_alone_is_harmless(self):
        self.assertEqual(self.run_for(QUERY_DEAD, 600), [])

    def test_expired_login_falls_back_to_local_link(self):
        self.assertEqual(self.run_for(EXPIRED, 600), [])
        self.run_for(EXPIRED_CUT, 600)
        self.assertEqual({n for n, _ in self.did}, {'uu'})                  # 可以重启 UU，但绝不重启电脑

    def test_cannot_tell(self):
        self.assertEqual(self.run_for(Look(cloud='unreachable', link=None), 600), [])


class Reboot(Case):
    def until_countdown(self):
        while not self.engine.reboot_at:
            self.now += self.engine.step(OFFLINE, self.cfg)
            self.assertLess(self.now, 1000 + 4000)

    def test_experiment_blocks_reboot(self):
        self.experiment = 'python.exe'
        self.assertNotIn('reboot', self.run_for(OFFLINE, 600))
        self.assertEqual(self.logs.count('python.exe 正在运行，先不重启电脑'), 1)

    def test_experiment_started_during_countdown(self):
        self.until_countdown()
        self.experiment = 'python.exe'
        self.engine.step(OFFLINE, self.cfg)
        self.assertIn('cancel', [n for n, _ in self.did])

    def test_recovery_during_countdown(self):
        self.until_countdown()
        self.engine.step(OK, self.cfg)
        self.assertEqual(self.did[-1][0], 'cancel')

    def test_query_failure_during_countdown(self):
        self.until_countdown()
        self.engine.step(Look(cloud='unreachable', net='down'), self.cfg)
        self.assertEqual(self.did[-1][0], 'cancel')

    def test_user_cancel_lasts_for_this_outage(self):
        self.until_countdown()
        self.engine.cancel('手动取消')
        self.run_for(OFFLINE, 600)
        self.assertEqual(len(self.at('reboot')), 1)

    def test_switching_off_cancels(self):
        self.until_countdown()
        self.cfg['reboot'] = False
        self.engine.step(OFFLINE, self.cfg)
        self.assertEqual(self.did[-1][0], 'cancel')

    def test_never_loops(self):
        self.until_countdown()
        self.engine = guard.Engine(self.act, lambda k, m: None, lambda: self.now)      # 重启后是全新的进程
        self.run_for(OFFLINE, 24 * 60)
        self.assertEqual(len(self.at('reboot')), 1)
        self.run_for(OK, 10)
        self.assertFalse(store.read('reboot.json')['latched'])
        self.run_for(OFFLINE, 60)
        self.assertEqual(len(self.at('reboot')), 2)                         # 恢复过、又隔了 6 小时以上，才允许下一次

    def test_six_hours_between_reboots(self):
        self.until_countdown()
        self.run_for(OK, 10)
        self.run_for(OFFLINE, 300)
        self.assertEqual(len(self.at('reboot')), 1)

    def test_broken_lock_file_means_no_reboot(self):
        (store.DATA / 'reboot.json').write_text('{oops')
        self.assertNotIn('reboot', self.run_for(OFFLINE, 120))

    def test_refused_reboot_is_retried(self):
        self.act.reboot = lambda s: self.do('refused', False)
        self.run_for(OFFLINE, 40)
        self.assertGreater(len(self.at('refused')), 1)
        self.assertEqual(self.logs.count('Windows 拒绝了重启请求'), 1)
        self.act.reboot = lambda s: self.do('reboot', True)
        self.run_for(OFFLINE, 2)
        self.assertEqual(len(self.at('reboot')), 1)

    def test_sleep_does_not_count_as_offline(self):
        """睡着之前就离线，睡了一夜，醒来不能马上重启电脑"""
        self.run_for(OFFLINE, 5)
        self.now += 8 * 3600
        self.engine.woke()
        woke, self.did = self.now - 1000, []
        self.run_for(lambda t: OFFLINE if t < 60 else OK, 5)
        self.assertEqual(self.did, [])                                      # 两分钟内自己连回来，什么都不做
        self.now += 8 * 3600
        self.engine.woke()
        self.run_for(OFFLINE, 40)
        self.assertGreaterEqual(self.at('reboot')[0] - woke - 8 * 3600, 30 * 60)

    def test_sleep_during_countdown(self):
        self.until_countdown()
        self.engine.woke()
        self.assertEqual((self.did[-1][0], self.engine.reboot_at), ('cancel', 0))

    def test_no_lock_no_reboot(self):
        with patch.object(store, 'write', lambda *a: False):
            self.assertNotIn('reboot', self.run_for(OFFLINE, 120))


class AnyOrder(Case):
    def test_rules_hold_in_chaos(self):
        """随机的故障顺序、随机改设置，几条铁律必须一直成立"""
        looks = [OK, OK, OFFLINE, OFFLINE, OFFLINE, OFFLINE, NO_HOST, STOPPED, CAMPUS_DOWN, PORTAL, QUERY_DEAD, EXPIRED, EXPIRED_CUT,
                 Look(service='missing', process=False, cloud='offline'), Look(cloud='gone'), Look(cloud='offline', updating=True), Look(cloud='unreachable', link=None),
                 Look(tun=True), Look(tun=False), Look(tun=True, cloud='unreachable', net='down')]
        reboots = 0
        for seed in range(40):
            rng = random.Random(seed)
            self.now, self.did, begin = 1000.0 + seed * 1e6, [], None
            self.engine = guard.Engine(self.act, lambda k, m: None, lambda: self.now)
            for _ in range(rng.randrange(20, 60)):
                s, until = rng.choice(looks), self.now + rng.choice((20, 90, 400, 2500, 8000))
                self.experiment, self.live = rng.choice((None, None, None, 'python.exe')), rng.random() < .2
                if rng.random() < .3:
                    self.cfg.update(reboot=rng.random() < .8, fix_uu=rng.random() < .8, fix_net=rng.random() < .8, tun=True,
                                    reboot_after=rng.choice(store.REBOOT_AFTER), interval=rng.choice(store.INTERVALS))
                while self.now < until:
                    if s.net != 'ok' or guard.judge(s) == 'ok':
                        begin = None
                    elif s.cloud == 'offline':
                        begin = begin or self.now
                    count = len(self.did)
                    pause = self.engine.step(s, self.cfg)
                    self.assertTrue(1 <= pause <= self.cfg['interval'], pause)
                    for name, _ in self.did[count:]:
                        if name == 'reboot':
                            reboots += 1
                            self.assertTrue(self.cfg['reboot'] and not self.experiment and s.cloud == 'offline' and s.net == 'ok')
                            self.assertGreaterEqual(self.now - begin, self.cfg['reboot_after'] * 60)
                        if name == 'uu':
                            self.assertTrue(self.cfg['fix_uu'] and s.net == 'ok' and s.service != 'missing')
                        if name == 'net':
                            self.assertTrue(self.cfg['fix_net'] and s.net == 'down')
                    if self.engine.reboot_at and rng.random() < .1:
                        self.engine.cancel('手动取消')
                    self.now += pause
            for name, gap in (('reboot', guard.REBOOT_GAP), ('uu', guard.RETRY), ('net', guard.RETRY)):
                times = self.at(name)
                if name == 'reboot':                                        # 倒计时被取消的不算，只看真正重启了的
                    steps = [x for x in self.did if x[0] in ('reboot', 'cancel')]
                    times = [t for (n, t), after in zip(steps, steps[1:] + [('', 0)]) if n == 'reboot' and after[0] != 'cancel']
                self.assertTrue(all(b - a >= gap for a, b in zip(times, times[1:])), (seed, name, [x for x in self.did if x[0] in ('reboot', 'cancel')]))
        self.assertGreater(reboots, 5)                                     # 确认真的走到过重启这一步，测试不是空转


class Repair(unittest.TestCase):
    """修网络时只碰出问题的那张网卡。命令全部是假的。"""
    WIRED = {'name': '以太网', 'up': True, 'off': False, 'wifi': False, 'ip': True, 'dhcp': True, 'gate': True}
    WIFI = {**WIRED, 'name': 'WLAN', 'wifi': True}
    GONE = {'up': False, 'ip': False, 'gate': None}

    def fix(self, *cards):
        ran = []
        with patch.object(windows, 'adapters', lambda: list(cards)), \
             patch.object(windows, 'run', lambda *a, **k: ran.append(' '.join(a)) or (True, '')), \
             patch.object(windows, 'powershell', lambda a, **k: ran.append(a) or (True, '')):
            ok, what = windows.fix_network()
        self.assertTrue(ok)
        return what, ran

    def test_router_reachable_means_problem_is_outside(self):
        self.assertEqual(self.fix(self.WIRED, {**self.WIFI, 'gate': False})[0], '刷新 DNS')

    def test_no_ip(self):
        what, ran = self.fix({**self.WIRED, 'ip': False, 'gate': None}, {**self.WIFI, **self.GONE})
        self.assertEqual(what, '刷新 DNS、重新获取 IP（以太网）')
        self.assertIn('ipconfig.exe /renew 以太网', ran)

    def test_has_ip_but_router_unreachable(self):
        self.assertEqual(self.fix({**self.WIRED, 'gate': False})[0], '刷新 DNS、重启网卡（以太网）')

    def test_wifi_dropped(self):
        self.assertEqual(self.fix({**self.WIRED, **self.GONE}, {**self.WIFI, **self.GONE})[0], '刷新 DNS、重启网卡（WLAN）')

    def test_disabled_card_and_instrument_port_are_left_alone(self):
        static = {**self.WIRED, 'name': '仪器', 'dhcp': False, 'gate': None}
        self.assertEqual(self.fix({**self.WIFI, **self.GONE, 'off': True}, static)[0], '刷新 DNS')

    def test_adapter_query_failed(self):
        self.assertEqual(self.fix()[0], '刷新 DNS')

    def test_reboot_is_forced(self):
        with patch.object(windows, 'run', lambda *a, **k: (a, '')):
            self.assertEqual(windows.reboot(60)[:4], ('shutdown.exe', '/r', '/t', '60'))    # /t 大于 0 时 Windows 自动带 /f

    def test_restart_kills_stuck_service(self):
        state, killed, host = ['running'], [], SimpleNamespace(kill=lambda: (killed.append(1), state.__setitem__(0, 'stopped')))
        def run(*a, **k):
            if a[1] == 'start': state[0] = 'running'
            return True, ''
        with patch.object(windows, 'service', lambda: state[0]), patch.object(windows, 'processes', lambda *n: [host]), \
             patch.object(windows, 'run', run), patch.object(windows.time, 'sleep'), patch.object(windows, 'wait', lambda c, s: c()):
            self.assertEqual(windows.restart_uu(), (True, '（服务卡住，已强制结束）'))
        self.assertTrue(killed)

    def test_connection_addresses(self):
        for address, outside in (('106.2.1.1', True), ('198.18.0.9', True), ('::ffff:106.2.1.1', True), ('10.1.2.3', False), ('127.0.0.1', False), ('fe80::1%12', False)):
            self.assertEqual(windows._outside(address), outside, address)


class Tun(Case):
    def test_rolls_back_only_fresh_tun(self):
        self.cfg['tun'] = True
        self.run_for(Look(tun=False), 4)
        self.now += self.engine.step(Look(tun=True), self.cfg)
        self.run_for(Look(tun=True, cloud='unreachable', net='down'), 1)
        self.assertEqual(self.did[0][0], 'tun_off')

    def test_old_tun_is_left_alone(self):
        self.cfg['tun'] = True
        self.run_for(Look(tun=True), 4)
        self.assertNotIn('tun_off', self.run_for(Look(tun=True, cloud='unreachable', net='down'), 10))


class Storage(Case):
    def test_full_disk_is_not_fatal(self):
        with patch.object(store.Path, 'open', side_effect=OSError(28, 'No space left')):
            self.assertFalse(store.log('ok', 'x'))                          # 记不下来也不能停掉守护
            self.assertFalse(store.write('status.json', {}))
            self.run_for(lambda t: OFFLINE if t < 50 else OK, 5)
        self.assertEqual(self.did, [('uu', 30)])

    def test_bad_config_falls_back(self):
        store.write('config.json', {'interval': 7, 'reboot': 'yes', 'keep': ['a.exe', 3, ' '], 'reboot_after': 1})
        cfg = store.config()
        self.assertEqual((cfg['interval'], cfg['reboot'], cfg['keep'], cfg['reboot_after']), (120, False, ['a.exe'], 30))
        (store.DATA / 'config.json').write_text('[')
        self.assertEqual(store.config(), store.DEFAULTS)

    def test_power_cut_leaves_garbage(self):
        for name in ('config.json', 'status.json', 'session.json', 'login.json', 'reboot.json', 'command', 'events.jsonl', 'history.jsonl'):
            (store.DATA / name).write_bytes(b'\0' * 64)
        self.assertEqual((store.config(), store.login(), store.command(), store.tail('events.jsonl', 5)), (store.DEFAULTS, {}, None, []))
        guard.Recorder().save(OK, self.engine, 120)
        self.assertEqual(store.read('status.json')['cloud'], 'online')

    def test_commands(self):
        store.command('check')
        self.assertEqual((store.command(), store.command()), ('check', None))

    def test_log_rotates(self):
        for i in range(9000):
            store.append('events.jsonl', {'m': f'第 {i} 条记录，凑点长度凑点长度凑点长度'}, limit=200_000)
        self.assertEqual([r['m'][:8] for r in store.tail('events.jsonl', 2)], ['第 8998 条', '第 8999 条'])
        self.assertLess(sum(f.stat().st_size for f in store.DATA.iterdir()), 500_000)

    def test_login_is_encrypted(self):
        store.save_login({'token': 'secret-token'})
        self.assertNotIn('secret', (store.DATA / 'login.json').read_text())
        self.assertEqual(store.login(), {'token': 'secret-token'})
        (store.DATA / 'login.json').write_text('"broken"')
        self.assertEqual(store.login(), {})

    def test_folder_made_by_someone_else(self):
        """ProgramData 里谁都能建文件夹。别人抢先建好的先收归管理员，收不回来才挪开"""
        data, ran = store.DATA / 'RemoteGuard', []
        (data / '原来的').mkdir(parents=True)
        def prepare(*ours, run=lambda a, **k: ran.append(a)):
            ran.clear()
            answers = list(ours)
            with patch.object(store, 'DATA', data), patch.object(subprocess, 'run', run), patch.object(store, '_ours', lambda p: answers.pop(0)):
                self.prepare()
            return os.listdir(data), len(ran), len(os.listdir(data.parent))
        self.assertEqual(prepare(True), (['原来的'], 0, 1))                 # 本来就归管理员，不动
        self.assertEqual(prepare(False, True), (['原来的'], 4, 1))          # 收回来了，东西都留着
        def blocked(*_, **__): raise PermissionError
        self.assertEqual(prepare(False, run=blocked), (['原来的'], 0, 1))   # 安全软件不让改权限，照常用，不能每次打开都换新的
        self.assertEqual(prepare(False, False, True), ([], 8, 2))           # 收不回来，另建一个；原来的只是挪开，没有删

    def test_folder_pointing_elsewhere(self):
        data, other = store.DATA / 'RemoteGuard', store.DATA / '别处'
        other.mkdir()
        _winapi.CreateJunction(str(other), str(data))
        with patch.object(store, 'DATA', data), patch.object(subprocess, 'run'):
            self.prepare()
        self.assertFalse(data.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        self.assertTrue(other.exists())

    @unittest.skipUnless(ctypes.windll.shell32.IsUserAnAdmin(), '要用管理员身份')
    def test_permissions_for_real(self):
        data = store.DATA / 'RemoteGuard'
        data.mkdir()
        (data / 'config.json').write_text('{"interval": 300}')
        with patch.object(store, 'DATA', data):
            self.assertTrue(store._claim() and store._ours(data))
            self.assertEqual(store.config()['interval'], 300)
            self.assertTrue(store.update(interval=600))
        for path in (data, data / 'config.json'):
            who = subprocess.run(['icacls.exe', str(path), '/save', str(store.DATA / 'acl'), '/q'], capture_output=True) and (store.DATA / 'acl').read_text('utf-16-le')
            self.assertEqual(set(re.findall(r';;;([^)]+)\)', who)), {'SY', 'BA'})        # 只剩系统和管理员组

    def test_half_written_log_line(self):
        store.log('ok', '一')
        with (store.DATA / 'events.jsonl').open('a', encoding='utf8') as f: f.write('{"t": 1, "k')
        self.assertEqual([r['m'] for r in store.tail('events.jsonl', 9)], ['一'])


class Cloud(unittest.TestCase):
    ROW = {'device_id': 'abc', 'alias': '台式机', 'status': 'CONNECTED', 'publisher_availability_status': 'ready', 'participants_info': [], 'update_started_at': 0}

    def test_rows(self):
        d = uu._device(self.ROW)
        self.assertEqual((d['online'], d['session'], d['updating']), (True, None, False))
        self.assertFalse(uu._device({**self.ROW, 'publisher_availability_status': 'offline'})['online'])
        self.assertIsNone(uu._device({**self.ROW, 'status': 'SOMETHING_NEW'})['online'])
        self.assertEqual(uu._device({**self.ROW, 'participants_info': [{'alias': '笔记本', 'controlled_time': 60}]})['session'], {'name': '笔记本', 'seconds': 60})

    def test_changed_api_counts_as_unreachable(self):
        """UU 改了接口，守护要当作查不到，改看本机的连接，不能卡在出错上"""
        class Reply:
            status = 200
            def __init__(self, data): self.data = data
            def read(self): return json.dumps({'code': 0, 'data': self.data}).encode()
            def __enter__(self): return self
            def __exit__(self, *_): pass
        for data in (None, [], 'x', {}, {'my_binded_devices': {'a': 1}}, {'my_binded_devices': 5},
                     {'my_binded_devices': [{**self.ROW, 'participants_info': 3}]}, {'my_binded_devices': [{**self.ROW, 'participants_info': [{'controlled_time': '很久'}]}]}):
            with patch.object(uu, '_http', SimpleNamespace(open=lambda *_, **__: Reply(data))):
                if data == {'my_binded_devices': {'a': 1}}:
                    self.assertEqual(uu.devices({}), [])
                else:
                    self.assertRaises(uu.Unreachable, uu.devices, {})

    def test_windows_checks_certificates(self):
        """Python 自己验证时，新装的系统常因为缺根证书连不上"""
        contexts = [h._context for h in uu._http.handlers if isinstance(h, uu.urllib.request.HTTPSHandler)]
        self.assertEqual([type(c) for c in contexts], [truststore.SSLContext])
        self.assertTrue(contexts[0].check_hostname)

    def test_scan_login(self):
        """没人扫时服务器不回答，是正常等待；过期自动换码；扫码确认后拿到登录"""
        token = 'x.' + uu.base64.urlsafe_b64encode(b'{"csrf": "c"}').decode().rstrip('=') + '.x'
        answers = [uu.NoAnswerYet(), {'status': 2}, uu.NoAnswerYet(), {'status': 4}, {'token': token, 'user_id': 'u'}, uu.CodeExpired(), {'status': 3}]
        def call(method, path, cred, body=None, timeout=0):
            if path.endswith('gen/login'):
                return {'qrcode_jump_url': 'https://example.com/q', 'status_query_ticket': 't'}
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(uu, '_call', call):
            scan = uu.QrLogin({'device_id': 'd', 'token': '旧的'})
            scan.new_code()
            self.assertEqual([scan.poll() for _ in range(4)], ['waiting', 'scanned', 'scanned', 'done'])
            self.assertEqual((scan.cred['token'], scan.cred['csrf'], scan.cred['device_id']), (token, 'c', 'd'))
            self.assertEqual([scan.poll() for _ in range(2)], ['renew', 'renew'])

    def test_server_silence_and_outage_are_told_apart(self):
        class Opener:
            def __init__(self, error): self.error = error
            def open(self, *_, **__): raise self.error
        for error, kind in ((TimeoutError(), uu.NoAnswerYet), (uu.urllib.error.URLError(TimeoutError()), uu.Unreachable), (ConnectionResetError(), uu.Unreachable)):
            with patch.object(uu, '_http', Opener(error)), self.assertRaises(uu.Unreachable) as caught:
                uu._call('GET', '/x', {})
            self.assertIs(type(caught.exception), kind)


class Daemon(Case):
    def test_survives_errors(self):
        class Stop(BaseException): pass
        ticks = []
        def broken(cfg, cred):
            ticks.append(1)
            if len(ticks) == 3: raise Stop
            raise RuntimeError('意外')
        clock = [0.0]
        with patch.object(guard, '_single', lambda: True), patch.object(guard, 'look', broken), patch.object(guard.threading, 'Thread'), \
             patch.object(guard.time, 'monotonic', lambda: clock[0]), patch.object(guard.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertRaises(Stop, guard.daemon)
        self.assertEqual(len(ticks), 3)

    def sleep_through(self, while_looking):
        """守护在第二次检查前（或查到一半时）睡了 3 小时，返回每次检查开始的时间"""
        class Stop(BaseException): pass
        clock, naps, looks = [5000.0], [0], []
        def nap():
            naps[0] = 3 * 3600
            clock[0] += 3 * 3600
        def sleep(seconds):
            clock[0] += seconds
            if len(looks) == 1 and not naps[0] and not while_looking: nap()
            if len(looks) == (4 if while_looking else 3): raise Stop
        def look(cfg, cred):
            looks.append(clock[0])
            if while_looking and len(looks) == 2:
                nap()
                return OFFLINE                                              # 睡前查的，醒来已经不算数
            return guard.Look()
        with patch.object(guard, '_single', lambda: True), patch.object(guard, 'look', look), patch.object(guard, 'asleep', lambda: naps[0]), \
             patch.object(guard.threading, 'Thread'), patch.object(guard.time, 'sleep', sleep), patch.object(guard.time, 'monotonic', lambda: clock[0]), \
             patch.object(guard.time, 'time', lambda: 1_800_000_000 + clock[0]), patch.object(guard.psutil, 'boot_time', lambda: 1_800_000_000):
            self.assertRaises(Stop, guard.daemon)
        events = [r['m'] for r in store.tail('events.jsonl', 9)]
        self.assertEqual(events[1:], ['电脑睡眠或关机了 3 小时，这段时间连不上'])
        self.assertEqual([r['v'] for r in store.tail('history.jsonl', 9)], ['ok', 'off', 'ok'])
        return [round(b - a) for a, b in zip(looks, looks[1:])]

    def test_sleep_is_noticed(self):
        """电脑睡了一觉：记一笔，表盘上这段不算在线，醒来马上检查"""
        self.assertEqual(self.sleep_through(False), [3 * 3600 + 1, 120])

    def test_sleep_while_looking(self):
        self.assertEqual(self.sleep_through(True), [120, 3 * 3600, 120])

    def test_asleep_is_real(self):
        self.assertGreater(guard.asleep(), -1)
        self.assertLess(guard.asleep(), guard.time.monotonic())

    def test_quits_when_asked(self):
        """只认启动之后收到的命令；上次剩下的不算，不然一启动就退出"""
        store.command('quit')
        looks = []
        def look(cfg, cred):
            looks.append(1)
            store.command('quit')
            return guard.Look()
        with patch.object(guard, '_single', lambda: True), patch.object(guard, 'look', look), patch.object(guard.threading, 'Thread'), patch.object(guard.time, 'sleep', lambda s: None):
            guard.daemon()
        self.assertEqual(len(looks), 1)


if __name__ == '__main__':
    unittest.main()
