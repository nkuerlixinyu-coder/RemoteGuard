"""恢复流程的测试：假时钟 + 假动作，不会碰真实的网络、UU 和电源。运行：python -m unittest test_guard"""
import _winapi, ctypes, json, os, random, re, subprocess, tempfile, unittest
from types import SimpleNamespace
from unittest.mock import patch

import truststore

os.environ['REMOTEGUARD_DATA'] = os.path.join(tempfile.gettempdir(), 'remoteguard-test')      # 保险：漏了替换也不会碰到真数据
import guard, store, tun, uu, windows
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
TUN_BROKEN = Look(cloud='unreachable', net='down', link=False, tun=True)       # Clash 还回话，但走不通
TUN_STUCK = Look(cloud='unreachable', net='down', link=False, tun=None)        # Clash 的内核不回话了


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = patch.object(store, 'DATA', store.Path(self.dir.name)); p.start(); self.addCleanup(p.stop)
        self.prepare = store.prepare
        p = patch.object(store, 'prepare'); p.start(); self.addCleanup(p.stop)     # 测试不改任何文件夹的权限
        self.now = 1000.0
        p = patch.object(guard.time, 'time', lambda: 1_800_000_000 + self.now); p.start(); self.addCleanup(p.stop)
        self.did, self.logs, self.experiment, self.live, self.stuck = [], [], None, False, False
        self.results = {'net': (True, '刷新 DNS'), 'cards': (True, ''), 'uu': (True, '')}
        self.act = SimpleNamespace(
            refresh_network=lambda: self.do('net', self.results['net']), restart_cards=lambda: self.do('cards', self.results['cards']),
            restart_uu=lambda: self.do('uu', self.results['uu']), reboot=lambda s: self.do('reboot', True), cancel_reboot=lambda: self.do('cancel', True),
            tun_off=lambda: self.do('tun_off', True), tun_restart=lambda: self.do('tun_restart', True),
            clash_stuck=lambda: self.stuck, kill_clash=lambda: self.do('kill_clash', True),
            busy=lambda names: self.experiment, streaming=lambda: self.live)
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

    def run_rebooting(self, look, minutes):
        """和 run_for 一样，但重启电脑时真的“重启”：守护换成全新的，开机要两分钟，开机后先等三分钟"""
        begin, end = self.now, self.now + minutes * 60
        while self.now <= end:
            count = len(self.at('reboot'))
            self.now += self.engine.step(look(self.now - begin) if callable(look) else look, self.cfg)
            if len(self.at('reboot')) > count:
                self.now += guard.COUNTDOWN + 120
                self.engine = guard.Engine(self.act, lambda k, m: self.logs.append(m), lambda: self.now)
                self.engine.quiet_until = self.now + 180
        return [n for n, _ in self.did]

    def gaps(self, name):
        times = self.at(name)
        return [round(b - a) for a, b in zip(times, times[1:])]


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
    def test_outage_never_touches_uu(self):
        self.cfg['reboot'] = False
        self.assertEqual(set(self.run_for(CAMPUS_DOWN, 300)), {'net', 'cards'})
        gaps = self.gaps('net')                                             # 一轮修网络从刷新 DNS 开始
        self.assertTrue(all(g >= 600 for g in gaps[:2]) and all(g >= 3600 for g in gaps[2:]), gaps)

    def test_steps_in_order(self):
        """刷新 DNS → 重开 TUN → 重启网卡 → 关掉 TUN，每步之后等半分钟看有没有用"""
        self.cfg.update(tun=True, reboot=False)
        self.results['cards'] = (True, '重启网卡（以太网）')
        self.run_for(TUN_BROKEN, 4)
        self.assertEqual([n for n, _ in self.did], ['net', 'tun_restart', 'cards', 'tun_off'])
        self.assertTrue(all(b - a >= guard.SETTLE for a, b in zip([t for _, t in self.did], [t for _, t in self.did][1:])), self.did)
        self.assertEqual(self.logs[-1], '修复网络后还是上不了网')
        self.assertEqual(self.logs.count('修复网络后还是上不了网'), 1)                 # 一轮只说一次，不是每步都说

    def test_stops_when_a_step_works(self):
        self.cfg.update(tun=True)
        self.run_for(lambda t: OK if self.at('tun_restart') else TUN_BROKEN, 30)
        self.assertEqual([n for n, _ in self.did], ['net', 'tun_restart'])
        self.assertIn('修复网络：把 Clash 的 TUN 关掉又重新打开了', self.logs)
        self.assertTrue(self.logs[-1].startswith('已恢复在线'))

    def test_stuck_core_is_ended(self):
        self.cfg.update(tun=True)
        self.stuck = True
        self.run_for(lambda t: OK if self.at('kill_clash') else TUN_STUCK, 30)
        self.assertEqual([n for n, _ in self.did], ['net', 'kill_clash'])
        self.assertIn('修复网络：Clash 的内核没有响应，已强制结束它', self.logs)

    def test_no_clash_running(self):
        """读不到 TUN、也没有卡住的内核（比如 Clash 根本没开），Clash 这两步跳过"""
        self.cfg.update(tun=True, reboot=False)
        self.assertEqual(set(self.run_for(TUN_STUCK, 120)), {'net', 'cards'})

    def test_clash_is_left_alone_when_switched_off(self):
        self.cfg['reboot'] = False
        self.stuck = True
        self.assertEqual(set(self.run_for(TUN_BROKEN, 300)), {'net', 'cards'})

    def test_cards_restarted_at_most_twice(self):
        self.cfg['reboot'] = False
        self.results['cards'] = (True, '重启网卡（以太网）')
        self.run_for(CAMPUS_DOWN, 600)
        self.assertEqual(len(self.at('cards')), guard.CARDS)
        self.assertGreater(len(self.at('net')), 5)                          # 其他几步照常每小时一轮

    def test_reboots_every_half_hour_at_most_five_times(self):
        self.run_rebooting(CAMPUS_DOWN, 8 * 60)
        reboots = self.at('reboot')
        self.assertEqual(len(reboots), 5)
        self.assertGreaterEqual(reboots[0], 30 * 60)
        self.assertTrue(all(g >= 30 * 60 for g in self.gaps('reboot')), self.gaps('reboot'))
        self.assertLess(reboots[-1], 3 * 3600)                              # 30 分钟一次，两个半小时左右用完
        self.assertIn('已经自动重启了 5 次，不再重启电脑', self.logs)
        self.assertEqual(store.read('reboot.json')['count'], 5)
        self.assertGreater(len([t for t in self.at('net') if t > reboots[-1]]), 3)      # 不再重启后，网络照常每小时修一轮

    def test_count_starts_over_after_an_hour_back_online(self):
        self.run_rebooting(CAMPUS_DOWN, 4 * 60)
        self.run_rebooting(OK, 50)
        self.run_rebooting(CAMPUS_DOWN, 60)
        self.assertEqual(len(self.at('reboot')), 5)                         # 才好了 50 分钟，还算同一次
        self.run_rebooting(OK, 70)
        self.assertEqual(store.read('reboot.json')['count'], 0)
        self.assertIn('已经稳定 1 小时，自动重启的次数重新算', self.logs)
        self.run_rebooting(CAMPUS_DOWN, 40)
        self.assertEqual(len(self.at('reboot')), 6)

    def test_flapping_is_still_capped(self):
        """每次重启后好一会儿又断：不能无休止地重启下去"""
        self.run_rebooting(lambda t: OK if t % 3000 < 600 else CAMPUS_DOWN, 24 * 60)
        self.assertEqual(len(self.at('reboot')), 5)

    def test_reboot_limit_can_be_changed(self):
        self.cfg['reboot_max'] = 1
        self.run_rebooting(CAMPUS_DOWN, 300)
        self.assertEqual(len(self.at('reboot')), 1)

    def test_offline_after_outage_keeps_the_clock(self):
        """断网 20 分钟，网好了 UU 还是离线：一共 30 分钟就该重启，不从头算"""
        self.run_for(lambda t: CAMPUS_DOWN if t < 20 * 60 else OFFLINE, 40)
        self.assertLess(self.at('reboot')[0], 32 * 60)
        self.assertLess(self.at('uu')[0], self.at('reboot')[0])            # 网好以后先重启过 UU

    def test_last_night(self):
        """12-15 晚上：有线网断了一下，Wi-Fi 自动连上又断开，之后 Clash 的内核卡住，网断了一夜。
        新的流程：刷新 DNS 没用，就结束卡住的内核，两分钟内恢复"""
        self.cfg.update(tun=True)
        self.stuck = True
        self.run_for(lambda t: OK if t < 60 or self.at('kill_clash') else TUN_STUCK, 9 * 60)
        self.assertEqual([n for n, _ in self.did], ['net', 'kill_clash'])
        self.assertEqual(self.logs, ['电脑上不了网', '修复网络：刷新 DNS', '修复网络：Clash 的内核没有响应，已强制结束它', '已恢复在线，中断了 1 分钟'])

    def test_last_night_if_nothing_helps(self):
        """结束内核也没用：每轮修完还是不通，满 30 分钟重启电脑"""
        self.cfg.update(tun=True)
        self.stuck = True
        self.run_rebooting(TUN_STUCK, 9 * 60)
        self.assertEqual(len(self.at('reboot')), 5)
        self.assertEqual(self.did[:3], [('net', 15), ('kill_clash', 45), ('cards', 75)])
        first = next(m for m in self.logs if '秒后重启电脑' in m)
        self.assertEqual(first, '断网 30 分钟还没恢复，60 秒后重启电脑（第 1 次，最多 5 次）')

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

    def test_unclear_during_countdown(self):
        for look in (Look(cloud='unreachable', link=None), PORTAL):
            self.until_countdown()
            self.engine.step(look, self.cfg)
            self.assertEqual(self.did[-1][0], 'cancel')
            self.assertEqual(store.read('reboot.json')['count'], 0)         # 没重启成，不算一次

    def test_network_drop_during_countdown(self):
        self.until_countdown()
        self.engine.step(CAMPUS_DOWN, self.cfg)
        self.assertEqual(self.did[-1][0], 'reboot')                         # 断网也该重启，接着倒计时

    def test_user_cancel_lasts_for_this_outage(self):
        self.until_countdown()
        self.engine.cancel('手动取消', hold=True)
        self.run_for(OFFLINE, 600)
        self.engine = guard.Engine(self.act, lambda k, m: self.logs.append(m), lambda: self.now)      # 守护重启过也一样
        self.run_for(OFFLINE, 120)
        self.assertEqual(len(self.at('reboot')), 1)
        self.assertIn('这次断开时取消过重启，先不再重启电脑', self.logs)
        self.run_for(OK, 5)
        self.run_for(OFFLINE, 40)
        self.assertEqual(len(self.at('reboot')), 2)                         # 恢复过，下一次断开又可以重启

    def test_switching_off_cancels(self):
        self.until_countdown()
        self.cfg['reboot'] = False
        self.engine.step(OFFLINE, self.cfg)
        self.assertEqual(self.did[-1][0], 'cancel')

    def test_offline_reboots_at_most_five_times(self):
        self.run_rebooting(OFFLINE, 24 * 60)
        self.assertEqual(len(self.at('reboot')), 5)
        self.assertTrue(all(g >= 30 * 60 for g in self.gaps('reboot')), self.gaps('reboot'))
        reboots = self.at('reboot')
        self.assertLess(self.at('uu')[0], reboots[0])                       # 每次开机都先重启 UU，还不行才再重启电脑
        self.assertTrue(all(any(a < t < b for t in self.at('uu')) for a, b in zip(reboots, reboots[1:])))

    def test_old_record_is_understood(self):
        """2.2 留下的记录：重启过一次"""
        store.write('reboot.json', {'t': 1_700_000_000, 'latched': True})
        self.run_rebooting(OFFLINE, 24 * 60)
        self.assertEqual(len(self.at('reboot')), 4)

    def test_countdown_not_counted_when_cancelled(self):
        self.until_countdown()
        self.assertEqual(store.read('reboot.json')['count'], 1)            # 发出重启前就记下
        self.engine.step(OK, self.cfg)
        self.assertEqual(store.read('reboot.json'), {'count': 0, 't': 0, 'held': False})

    def test_reboot_that_never_happened(self):
        """Windows 答应了却没重启：从那时起再等满 30 分钟才试下一次，也算一次"""
        self.until_countdown()
        first = self.at('reboot')[0]
        self.run_for(OFFLINE, 40)
        self.assertIn('电脑没有按计划重启', self.logs)
        self.assertGreaterEqual(self.at('reboot')[1] - first, 30 * 60 + 180)
        self.assertEqual(store.read('reboot.json')['count'], 2)

    def test_broken_lock_file_means_no_reboot(self):
        (store.DATA / 'reboot.json').write_text('{oops')
        self.assertNotIn('reboot', self.run_for(OFFLINE, 120))
        self.run_for(OK, 50)
        self.assertNotIn('reboot', self.run_for(OFFLINE, 60))              # 好了一会儿也不行
        self.run_for(OK, 70)
        self.assertIn('reboot', self.run_for(OFFLINE, 40))                 # 稳定一小时后换成新的记录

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
                 Look(tun=True), Look(tun=False), TUN_BROKEN, TUN_STUCK, Look(cloud='expired', net='down', link=False)]
        reboots = 0
        for seed in range(40):
            rng = random.Random(seed)
            self.now, self.did, begin = 1000.0 + seed * 1e6, [], None
            (store.DATA / 'reboot.json').unlink(missing_ok=True)
            self.engine = guard.Engine(self.act, lambda k, m: None, lambda: self.now)
            for _ in range(rng.randrange(20, 60)):
                s, until = rng.choice(looks), self.now + rng.choice((20, 90, 400, 2500, 8000))
                self.experiment, self.live, self.stuck = rng.choice((None, None, None, 'python.exe')), rng.random() < .2, rng.random() < .5
                self.results['cards'] = rng.choice(((True, ''), (True, '重启网卡（以太网）'), (False, '重启网卡（以太网）')))
                if rng.random() < .3:
                    self.cfg.update(reboot=rng.random() < .8, fix_uu=rng.random() < .8, fix_net=rng.random() < .8, tun=rng.random() < .8,
                                    reboot_after=rng.choice(store.REBOOT_AFTER), reboot_max=rng.choice(store.REBOOT_MAX), interval=rng.choice(store.INTERVALS))
                while self.now < until:
                    if guard.judge(s) == 'ok' or s.net == 'portal':
                        begin = None
                    elif guard.cut(s):
                        begin = begin or self.now
                    count = len(self.did)
                    pause = self.engine.step(s, self.cfg)
                    self.assertTrue(1 <= pause <= self.cfg['interval'], pause)
                    for name, _ in self.did[count:]:
                        if name == 'reboot':
                            reboots += 1
                            self.assertTrue(self.cfg['reboot'] and not self.experiment and guard.cut(s))
                            self.assertGreaterEqual(self.now - begin, self.cfg['reboot_after'] * 60)
                            self.assertLessEqual(store.read('reboot.json')['count'], self.cfg['reboot_max'])
                        if name == 'uu':
                            self.assertTrue(self.cfg['fix_uu'] and s.net == 'ok' and s.service != 'missing')
                        if name in ('net', 'cards'):
                            self.assertTrue(self.cfg['fix_net'] and s.net == 'down')
                        if name in ('tun_restart', 'kill_clash'):
                            self.assertTrue(self.cfg['tun'] and s.net == 'down' and (s.tun or self.stuck))
                        if name == 'tun_off':
                            self.assertTrue(self.cfg['tun'] and s.tun)
                    if self.engine.reboot_at and rng.random() < .1:
                        self.engine.cancel('手动取消', hold=True)
                    self.now += pause
            for name, gap in (('reboot', 600), ('uu', guard.RETRY), ('net', guard.RETRY)):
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
        """返回 (刷新这一步做了什么, 重启网卡这一步做了什么, 执行过的命令)"""
        ran = []
        with patch.object(windows, 'adapters', lambda: list(cards)), \
             patch.object(windows, 'run', lambda *a, **k: ran.append(' '.join(a)) or (True, '')), \
             patch.object(windows, 'powershell', lambda a, **k: ran.append(a) or (True, '')):
            (ok, refreshed), (fine, restarted) = windows.refresh_network(), windows.restart_cards()
        self.assertTrue(ok and fine)
        return refreshed, restarted, ran

    def test_router_reachable_means_problem_is_outside(self):
        self.assertEqual(self.fix(self.WIRED, {**self.WIFI, 'gate': False})[:2], ('刷新 DNS', ''))

    def test_no_ip(self):
        refreshed, restarted, ran = self.fix({**self.WIRED, 'ip': False, 'gate': None}, {**self.WIFI, **self.GONE})
        self.assertEqual((refreshed, restarted), ('刷新 DNS、重新获取 IP（以太网）', ''))
        self.assertIn('ipconfig.exe /renew 以太网', ran)

    def test_has_ip_but_router_unreachable(self):
        self.assertEqual(self.fix({**self.WIRED, 'gate': False})[:2], ('刷新 DNS', '重启网卡（以太网）'))

    def test_wifi_dropped(self):
        self.assertEqual(self.fix({**self.WIRED, **self.GONE}, {**self.WIFI, **self.GONE})[:2], ('刷新 DNS', '重启网卡（WLAN）'))

    def test_disabled_card_and_instrument_port_are_left_alone(self):
        static = {**self.WIRED, 'name': '仪器', 'dhcp': False, 'gate': None}
        self.assertEqual(self.fix({**self.WIFI, **self.GONE, 'off': True}, static)[:2], ('刷新 DNS', ''))

    def test_adapter_query_failed(self):
        self.assertEqual(self.fix()[:2], ('刷新 DNS', ''))

    def test_ends_only_clash_core(self):
        alive = {1: True, 2: True}
        core = lambda pid: SimpleNamespace(kill=lambda: alive.__setitem__(pid, False), is_running=lambda: alive[pid])
        with patch.object(windows, 'processes', lambda *names: [core(1), core(2)] if names == windows.CLASH else []), patch.object(windows.time, 'sleep'):
            self.assertTrue(windows.kill_clash())
        self.assertEqual(alive, {1: False, 2: False})
        with patch.object(windows, 'processes', lambda *names: []):
            self.assertFalse(windows.kill_clash())

    def test_clash_stuck(self):
        cards = {'Mihomo': SimpleNamespace(isup=True), '以太网': SimpleNamespace(isup=True)}
        for device, cores, stuck in (('Mihomo', ['core'], True), ('Mihomo', [], False), ('Meta', ['core'], False)):
            with patch.object(windows.psutil, 'net_if_stats', lambda: cards), patch.object(windows, 'processes', lambda *n: cores):
                self.assertEqual(windows.clash_stuck(device), stuck, (device, cores))

    def test_wifi_name(self):
        text = '\r\n系统上有 1 个接口:\r\n\r\n    名称                   : WLAN 4\r\n    状态                   : 已连接\r\n    SSID                   : 实验室\r\n    AP BSSID               : 14:75:5b:a8:e8:41\r\n'
        for raw in (text.encode('utf8'), text.encode('gbk')):              # 系统设置不同，netsh 输出的编码也不同
            with patch.object(windows.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=raw)), patch.object(windows, 'OEM', 'gbk'):   # 当成中文系统，跑测试的可能是英文系统
                self.assertEqual(windows.ssid('WLAN 4'), '实验室')
        with patch.object(windows.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='    名称 : WLAN 4\r\n    状态 : 已断开连接\r\n'.encode('utf8'))):
            self.assertEqual(windows.ssid('WLAN 4'), '')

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

    def test_old_tun_is_restarted_before_switched_off(self):
        """开了很久的 TUN 断了：不马上关掉，先按修网络的顺序来"""
        self.cfg.update(tun=True, reboot=False)
        self.run_for(Look(tun=True), 4)
        self.assertEqual([n for n in self.run_for(TUN_BROKEN, 10) if n != 'cards'], ['net', 'tun_restart', 'tun_off'])


class Clash(unittest.TestCase):
    """和 Clash 说话的那一层，管道换成假的"""
    def setUp(self):
        self.on, self.sent = True, []
        def request(config, body=b''):
            self.sent.append(body)
            if body:
                self.on = body == tun.ON
                return None
            return self.on
        for target, name, value in ((tun, '_request', request), (tun.time, 'sleep', lambda s: None), (tun, '_stuck', None)):
            p = patch.object(target, name, value); p.start(); self.addCleanup(p.stop)

    def test_restart(self):
        self.assertTrue(tun.restart('x'))
        self.assertEqual(self.sent, [tun.OFF, tun.ON, b''])

    def test_turn_off(self):
        self.assertTrue(tun.turn_off('x'))
        self.assertEqual(self.sent, [tun.OFF, b''])
        self.assertFalse(tun.state('x'))

    def test_stuck_pipe(self):
        """内核不回话：等一会儿就放弃；上次的还卡着，就不再去碰"""
        gate = __import__('threading').Event()
        self.addCleanup(gate.set)
        with patch.object(tun, '_request', lambda config, body=b'': gate.wait(5)):
            self.assertIsNone(tun._guarded('x', wait=0.1))
            self.assertIsNone(tun.state('x'))
        gate.set()
        tun._stuck.join(1)
        self.assertTrue(tun.state('x'))

    def test_device(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'clash-verge.yaml')
            for text, name in (('mode: rule\ntun:\n  auto-route: true\n  device: Meta\n  enable: true\ndns:\n  device: x\n', 'Meta'),
                               ('tun:\n  enable: true\ndns:\n  device: x\n', 'Mihomo'), ('', 'Mihomo')):
                with open(path, 'w', encoding='utf8') as f:
                    f.write(text)
                self.assertEqual(tun.device(path), name)
            self.assertEqual(tun.device(os.path.join(folder, '没有这个文件')), 'Mihomo')


class Changes(unittest.TestCase):
    """网卡变化的记录：网卡和 Wi-Fi 名字都是假的"""
    def setUp(self):
        self.logs, self.now, self.listed = [], 0.0, 0
        self.up = {'以太网 2': True, 'WLAN 4': False, 'Mihomo': True, 'VMware Network Adapter VMnet8': True}
        def cards():
            self.listed += 1
            return {'以太网 2': False, 'WLAN 4': True}
        for target, name, value in ((guard.windows, 'cards', cards), (guard.windows, 'ssid', lambda card: '666666'),
                                    (guard.psutil, 'net_if_stats', lambda: {n: SimpleNamespace(isup=v) for n, v in self.up.items()})):
            p = patch.object(target, name, value); p.start(); self.addCleanup(p.stop)
        self.watch = guard.Watch(lambda k, m: self.logs.append(m), lambda: self.now)
        self.watch.check()                                                  # 第一次只记下现在的样子

    def change(self, **cards):
        self.up.update(cards)
        self.now += 5
        self.watch.check()

    def test_last_night(self):
        for wired, wifi in ((False, False), (False, True), (True, True), (True, False)):
            self.change(**{'以太网 2': wired, 'WLAN 4': wifi})
        self.assertEqual(self.logs, ['有线网断开了（以太网 2）', 'Wi-Fi 连上了「666666」（WLAN 4）', '有线网连上了（以太网 2）', 'Wi-Fi 断开了（WLAN 4）'])

    def test_virtual_cards_are_ignored(self):
        self.change(Mihomo=False, **{'VMware Network Adapter VMnet8': False})
        self.assertEqual(self.logs, [])

    def test_flapping_is_muted(self):
        for i in range(30):
            self.change(**{'以太网 2': bool(i % 2)})
        self.assertEqual(len(self.logs), 9)
        self.assertEqual(self.logs[-1], '网卡状态变化太频繁，先不逐条记录')
        self.now += 900
        self.change(**{'以太网 2': False})
        self.assertEqual(self.logs[-1], '有线网断开了（以太网 2）')         # 安静下来以后接着记

    def test_cards_listed_once_an_hour(self):
        for _ in range(250):
            self.now += 30
            self.watch.check()
        self.assertEqual(self.listed, 3)                                    # 开始时一次，之后每小时一次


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

    @unittest.skipUnless(ctypes.windll.shell32.IsUserAnAdmin(), '要用管理员身份')
    def test_data_folder(self):
        """ProgramData 里谁都能建文件夹。归管理员的接着用；别人建的、指到别处的都挪开，里面的东西不用也不碰"""
        data, elsewhere = store.DATA / 'RemoteGuard', store.DATA / '别处'
        def prepare():
            with patch.object(store, 'DATA', data):
                self.prepare()
            return sorted(os.listdir(data))
        def icacls(*what):
            self.assertEqual(subprocess.run(['icacls.exe', *map(str, what)], capture_output=True).returncode, 0)

        self.assertEqual(prepare(), [])
        icacls(data, '/save', store.DATA / 'acl')
        rights = (store.DATA / 'acl').read_text('utf-16-le')
        self.assertIn('D:P', rights)                                                    # 不跟着上一级的权限走
        self.assertEqual(sorted(re.findall(r'\(A;OICI;FA;;;(\w+)\)', rights)), ['BA', 'SY'])
        self.assertEqual(rights.count('('), 2)                                          # 只有系统和管理员，没有别人

        (data / 'config.json').write_text('{"interval": 600}')
        self.assertEqual(prepare(), ['config.json'])
        with patch.object(os.path, 'lexists', lambda path: False):                      # 另一个进程抢先一步建好了
            self.assertEqual(prepare(), ['config.json'])

        icacls(data, '/setowner', '*S-1-5-32-545')
        self.assertEqual(prepare(), ['events.jsonl'])                                   # 换了新的，并且记下来
        aside = next(store.DATA.glob('RemoteGuard-*'))
        self.assertEqual((aside / 'config.json').read_text(), '{"interval": 600}')      # 原来的只是改名，没有删
        self.assertIn(aside.name, (data / 'events.jsonl').read_text('utf8'))

        data.rename(store.DATA / '用过的')
        elsewhere.mkdir()
        _winapi.CreateJunction(str(elsewhere), str(data))
        self.assertEqual((prepare(), os.listdir(elsewhere)), (['events.jsonl'], []))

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
