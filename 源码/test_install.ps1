# 把打好的安装版真的装一遍：安装、开守护、开窗口、覆盖安装、卸载。
# 用的是测试专用的名字，和正式安装完全分开；修复开关全关，不会动网络和 UU。要用管理员身份运行
# -Shot 图片路径：打开窗口并截图（会在桌面上出现一会儿）
param([string]$Shot)
$ErrorActionPreference = 'Stop'
$name = 'RemoteGuardTest'; $folder = "$env:ProgramFiles\$name"; $data = "$env:ProgramData\$name"; $exe = "$folder\RemoteGuard.exe"
$key = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\$name"; $link = "$env:ProgramData\Microsoft\Windows\Start Menu\Programs\$name.lnk"
$setup = (Get-ChildItem (Join-Path (Split-Path $PSScriptRoot) '打包\RemoteGuard-*-setup.exe') | Sort-Object LastWriteTime | Select-Object -Last 1).FullName
$version = (Select-String -LiteralPath "$PSScriptRoot\guard.py" -Pattern "^VERSION = '(.+)'").Matches[0].Groups[1].Value

function Check($what, $ok) { if (!$ok) { throw "没通过：$what" }; "通过：$what" }
function Wait($condition, $seconds) { $end = (Get-Date).AddSeconds($seconds); while (!(& $condition)) { if ((Get-Date) -gt $end) { return $false }; Start-Sleep -Milliseconds 300 }; $true }
function Run($file, $arguments) { $p = Start-Process $file $arguments -PassThru; if (!$p.WaitForExit(200000)) { $p.Kill(); throw "$file 没有结束" }; $p.ExitCode }
function Status { try { Get-Content "$data\status.json" -Raw -Encoding utf8 | ConvertFrom-Json } catch { $null } }
function Guard { $s = Status; if ($s) { Get-CimInstance Win32_Process -Filter "ProcessId=$($s.pid)" } }
function Access($path) { (Get-Acl $path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) }
function Loose($path) { Access $path | Where-Object { $_.IdentityReference.Value -in 'S-1-5-32-545', 'S-1-5-11', 'S-1-1-0' -and $_.FileSystemRights -match 'Write|Modify|Full' } }
function Task { Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue }

if ((Test-Path $folder) -or (Test-Path $data) -or (Task)) { throw "上次测试的东西还在，先运行：`"$folder\卸载.exe`" /S /data /name=$name" }
"安装包：$setup"
Check '安装' ((Run $setup "/S /name=$name") -eq 0)
Check '登记的版本' ((Get-ItemProperty $key).DisplayVersion -eq $version)
Check '开始菜单' ((New-Object -ComObject WScript.Shell).CreateShortcut($link).TargetPath -eq $exe)
Check '普通用户不能改程序文件' (!(Loose $folder))

Check '开启守护' ((Run $exe "--resume --name $name") -eq 0)
Set-Content "$data\config.json" '{"fix_net": false, "fix_uu": false, "reboot": false, "interval": 30}' -Encoding ascii
Check '守护是刚装的这一份' ((Guard).ExecutablePath -eq "$folder\RemoteGuard-daemon.exe" -and (Status).version -eq $version)
Check '守护以系统身份运行' ((Invoke-CimMethod -InputObject (Guard) -MethodName GetOwnerSid).Sid -eq 'S-1-5-18')
$who = Access $data | ForEach-Object { $_.IdentityReference.Value } | Sort-Object -Unique
Check '数据只有管理员和系统能看' (!(Compare-Object $who @('S-1-5-18', 'S-1-5-32-544')))

if ($Shot) {
    $window = Start-Process $exe "--name $name" -PassThru
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    Add-Type -Namespace Native -Name Window -MemberDefinition '[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr FindWindow(string kind, string title);
        [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr window, [Out] int[] rect);'
    function Handle { [Native.Window]::FindWindow([NullString]::Value, $name) }
    Check '窗口打开' (Wait { (Handle) -ne [IntPtr]::Zero } 60)
    Check '界面加载出来' (Wait { Get-CimInstance Win32_Process -Filter "Name='msedgewebview2.exe' and ParentProcessId=$($window.Id)" } 30)      # 缺 WebView2 时弹的提示也叫这个名字
    Start-Sleep 8; Check '窗口没有自己退出' (!$window.HasExited)
    $area = [Windows.Forms.Screen]::PrimaryScreen.WorkingArea; $r = New-Object int[] 4; $null = [Native.Window]::GetWindowRect((Handle), $r)
    Check "窗口在屏幕中间（窗口 $r，屏幕 $($area.Width)×$($area.Height)）" ([math]::Abs($r[0] + $r[2] - $area.Left - $area.Right) -lt 40 -and [math]::Abs($r[1] + $r[3] - $area.Top - $area.Bottom) -lt 40)
    try {
        $area = [Windows.Forms.Screen]::PrimaryScreen.Bounds; $image = New-Object Drawing.Bitmap $area.Width, $area.Height
        [Drawing.Graphics]::FromImage($image).CopyFromScreen($area.Location, [Drawing.Point]::Empty, $area.Size); $image.Save($Shot)
    } catch { "没截到图：$_" }
}

$before = (Status).pid
Check '覆盖安装' ((Run $setup "/S /name=$name") -eq 0)
Check '守护换成新的，接着运行' ((Status).pid -ne $before -and (Guard).ExecutablePath -eq "$folder\RemoteGuard-daemon.exe")
if ($Shot) { Check '开着的窗口关掉了' $window.HasExited }
Check '设置还在' ((Get-Content "$data\config.json" -Raw | ConvertFrom-Json).interval -eq 30)

$last = (Status).pid
Check '卸载' ((Run "$folder\卸载.exe" "/S /data /name=$name") -eq 0)
Check '程序、数据、任务、登记、快捷方式都没了' (Wait { !(Test-Path $folder) -and !(Test-Path $data) -and !(Test-Path $key) -and !(Test-Path $link) -and !(Task) } 90)
Check '守护已经退出' (!(Get-Process -Id $last -ErrorAction SilentlyContinue))

$folder = "$env:SystemDrive\$name 2"; $null = New-Item -ItemType Directory $folder; Set-Content "$folder\RemoteGuard.exe" '别人放的'
icacls.exe $folder /grant '*S-1-5-32-545:(OI)(CI)F' /q | Out-Null
Check '有个文件夹普通用户能改' (Loose $folder)
Check '装到这个文件夹里' ((Run $setup "/S /name=$name `"/D=$folder`"") -eq 0)
Check '装完普通用户就不能改了' (!(Loose $folder) -and !(Loose "$folder\RemoteGuard-daemon.exe") -and !(Loose "$folder\_internal"))
Check '再卸载' ((Run "$folder\卸载.exe" "/S /data /name=$name") -eq 0)
Check '也都没了' (Wait { !(Test-Path $folder) -and !(Test-Path $key) } 90)
'全部通过'
