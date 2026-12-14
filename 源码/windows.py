"""和这台 Windows 打交道：看 UU 在不在跑、网通不通，以及动手修。"""
import http.client, ipaddress, json, os, re, subprocess, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

from store import NAME as TASK

SERVICE = 'GameViewerService'
HOST = 'GameViewerServer.exe'           # 被控进程：有它别人才连得进来


def run(*args, timeout=15):
    """执行系统命令，返回 (成功?, 输出)。超时或出错都算失败。"""
    try:
        done = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
        return done.returncode == 0, done.stdout.decode('utf8', 'replace')
    except (OSError, subprocess.TimeoutExpired):
        return False, ''


def powershell(script, timeout=30):
    return run('powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
               "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script, timeout=timeout)


def wait(condition, seconds):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= end:
            return False
        time.sleep(0.5)
    return True


# ---------- 看 ----------

def service():
    """running / stopped / missing / 其他过渡状态"""
    try:
        return psutil.win_service_get(SERVICE).status()
    except psutil.NoSuchProcess:
        return 'missing'
    except (psutil.Error, OSError):
        return 'unknown'


def processes(*names):
    names = {n.lower() for n in names}
    return [p for p in psutil.process_iter(['name']) if (p.info['name'] or '').lower() in names]


_FAKE = ipaddress.ip_network('198.18.0.0/15')       # Clash 开着 TUN 时，程序看到的是这个网段里的假地址


def _outside(address):
    ip = ipaddress.ip_address(address.split('%')[0])
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return ip.is_global or (ip.version == 4 and ip in _FAKE)


def linked(hosts):
    """被控进程有没有连着外网的长连接。有就说明它和网易的服务器还通着。"""
    for process in hosts:
        try:
            for c in process.net_connections('tcp'):
                if c.status == psutil.CONN_ESTABLISHED and c.raddr and _outside(c.raddr.ip):
                    return True
        except (psutil.Error, OSError, ValueError):
            return None
    return False


def local_ids():
    """UU 自己的配置里记着这台电脑的设备 ID，用来自动认出本机"""
    path = Path(os.environ.get('ProgramData', r'C:\ProgramData')) / 'Netease/GameViewer/user_setting.ini'
    try:
        return set(re.findall(r'^\[([^\]]+)\]', path.read_text('utf8', 'replace'), re.M)) - {'global'}
    except OSError:
        return set()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
# 固定应答的网页。只看"连没连上"不够：开着 TUN 时，连不存在的网址也会"连上"
PROBES = (('http://connect.rom.miui.com/generate_204', 204, b''),
          ('http://www.msftconnecttest.com/connecttest.txt', 200, b'Microsoft Connect Test'))


def _probe(item):
    url, status, body = item
    try:
        with _direct.open(url, timeout=5) as reply:
            return 'ok' if reply.status == status and reply.read(64) == body else 'portal'
    except urllib.error.HTTPError as error:
        return 'portal' if error.code < 400 else 'down'
    except (OSError, http.client.HTTPException):
        return 'down'


def internet():
    """ok 能上网 / portal 被登录页拦住（校园网、酒店常见）/ down 不通"""
    with ThreadPoolExecutor(len(PROBES)) as pool:
        seen = list(pool.map(_probe, PROBES))
    return next((x for x in ('ok', 'portal') if x in seen), 'down')


def streaming(seconds=3):
    """被控进程正忙着传画面吗？平台状态不准时，用它避免打断正在进行的远程"""
    hosts = processes(HOST)
    return any(load > 5 for load in _loads(hosts, seconds).values())


def busy(names, seconds=4):
    """名单里的程序有没有在干活（占用 CPU 才算，挂着不动的不算）。返回第一个的名字"""
    mine = {os.getpid(), os.getppid()}
    found = [p for p in processes(*names) if p.pid not in mine]
    loads = _loads(found, seconds)
    return next((p.info['name'] for p in found if loads.get(p.pid, 0) > 2), None)


def _loads(found, seconds):
    if not found:
        return {}
    for p in found:
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    time.sleep(seconds)
    loads = {}
    for p in found:
        try:
            loads[p.pid] = p.cpu_percent(None)
        except psutil.Error:
            pass
    return loads


# ---------- 修 ----------

# gate：能不能碰到网关（路由器）。很多校园网的网关不回应 ping，所以 ping 一下之后看邻居表，那个藏不住
_ADAPTERS = """Get-NetAdapter -Physical | ForEach-Object {
 $i = $_.ifIndex
 $ip = Get-NetIPAddress -InterfaceIndex $i -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {
   $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '169.254.*' }
 $if = Get-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4 -ErrorAction SilentlyContinue
 $gw = (Get-NetRoute -InterfaceIndex $i -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Select-Object -First 1).NextHop
 $gate = $null
 if ($ip -and $gw -and $gw -ne '0.0.0.0') {
   ping.exe -n 2 -w 1000 $gw | Out-Null
   $near = Get-NetNeighbor -InterfaceIndex $i -IPAddress $gw -ErrorAction SilentlyContinue
   $gate = [bool]$near -and "$($near.State)" -notin 'Unreachable', 'Incomplete' }
 [pscustomobject]@{ name=$_.Name; up=("$($_.Status)" -eq 'Up'); off=("$($_.Status)" -eq 'Disabled')
   wifi=($_.NdisPhysicalMedium -eq 9); ip=[bool]$ip; dhcp=("$($if.Dhcp)" -eq 'Enabled'); gate=$gate }
} | ConvertTo-Json -Compress"""


def adapters():
    ok, text = powershell(_ADAPTERS, timeout=45)
    try:
        rows = json.loads(text) if ok else []
    except ValueError:
        return []
    return rows if isinstance(rows, list) else [rows]


def fix_network():
    """按原因修，返回 (成功?, 做了什么)。
    碰得到路由器 → 问题在外面，只刷新 DNS；没有 IP → 重新获取；有 IP 却碰不到路由器、或 Wi-Fi 断着 → 重启这张网卡。
    用户自己禁用的网卡不动。"""
    ok, _ = run('ipconfig.exe', '/flushdns')
    done = ['刷新 DNS']
    cards = [c for c in adapters() if not c['off']]
    if any(c['gate'] for c in cards):
        return ok, done[0]
    for card in cards:
        if card['up'] and not card['ip'] and card['dhcp']:
            fine, what = run('ipconfig.exe', '/renew', card['name'], timeout=90)[0], '重新获取 IP'
        elif card['gate'] is False or (card['wifi'] and not any(c['up'] for c in cards)):
            name = card['name'].replace("'", "''")
            fine, what = powershell(f"Restart-NetAdapter -Name '{name}' -Confirm:$false", timeout=45)[0], '重启网卡'
        else:
            continue
        ok = ok and fine
        done.append(f"{what}（{card['name']}）")
    return ok, '、'.join(done)


def restart_uu():
    """重启 UU 服务；停不下来就结束残留进程再启动。返回 (成功?, 说明)"""
    if service() == 'missing':
        return False, '没有找到 UU 远程的服务'
    note = ''
    if service() != 'stopped':
        run('sc.exe', 'stop', SERVICE)
        if not wait(lambda: service() == 'stopped', 20):
            for process in processes('GameViewerService.exe', HOST, 'GameViewerHealthd.exe'):
                try:
                    process.kill()
                except psutil.Error:
                    pass
            note = '（服务卡住，已强制结束）'
            wait(lambda: service() == 'stopped', 5)
    run('sc.exe', 'start', SERVICE)
    if not wait(lambda: service() == 'running', 20):
        return False, '服务启动失败' + note
    if not wait(lambda: processes(HOST), 20):
        return False, '服务已启动，但被控进程没有出现' + note
    return True, note


def reboot(seconds):
    """倒计时大于 0 时 Windows 会强制关闭程序，不会被没保存的窗口卡住"""
    return run('shutdown.exe', '/r', '/t', str(seconds), '/c', 'RemoteGuard：UU 远程持续离线，即将重启电脑')[0]


def cancel_reboot():
    return run('shutdown.exe', '/a')[0]


# ---------- 后台守护：一个随开机启动的计划任务 ----------

def _task_xml(command, arguments, folder):
    from xml.sax.saxutils import escape
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>保持 UU 远程可连接。由 RemoteGuard 创建，可在程序里关闭。</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled></BootTrigger>
    <TimeTrigger><Repetition><Interval>PT1M</Interval></Repetition><StartBoundary>2026-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments><WorkingDirectory>{escape(folder)}</WorkingDirectory></Exec></Actions>
</Task>"""


def install(command, arguments, folder, temp, task=TASK):
    """注册并启动守护。不用登录 Windows 就能跑；意外退出后 1 分钟左右会被重新拉起。"""
    path = Path(temp) / 'task.xml'
    path.write_text(_task_xml(command, arguments, folder), 'utf-16')
    try:
        ok, _ = run('schtasks.exe', '/create', '/tn', task, '/xml', str(path), '/f', timeout=30)
    finally:
        path.unlink(missing_ok=True)
    return ok and run('schtasks.exe', '/run', '/tn', task)[0]


def pause(task=TASK):
    """停用，不再定时拉起。没注册过就返回 False"""
    return run('schtasks.exe', '/change', '/tn', task, '/disable')[0]


def end(task=TASK):
    return run('schtasks.exe', '/end', '/tn', task)[0]


def uninstall(task=TASK):
    return run('schtasks.exe', '/delete', '/tn', task, '/f')[0]


def installed(task=TASK):
    """返回任务指向的程序路径；没注册返回 ''"""
    ok, text = powershell(f"$a=(Get-ScheduledTask -TaskName '{task}' -TaskPath '\\').Actions[0]; $a.Execute+' '+$a.Arguments", timeout=20)
    return text.strip() if ok else ''
