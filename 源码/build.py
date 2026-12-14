"""测试并打包：python build.py
在上一层的“打包”文件夹里生成安装版（setup.exe）和绿色版（portable.zip，解压就能用）。
第一次会在临时目录里建好环境、装好依赖，之后直接用。全程不碰正在运行的守护。"""
import hashlib, importlib.metadata, os, shutil, subprocess, sys, tempfile, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = Path(tempfile.gettempdir()).resolve() / 'RemoteGuard-build'
OUT = HERE.parent / '打包'
NET = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319'       # Windows 自带的 C# 编译器在这里

VERSION_INFO = '''VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}),
  kids=[StringFileInfo([StringTable('080404b0', [
    StringStruct('FileDescription', '{title}'), StringStruct('ProductName', 'RemoteGuard'),
    StringStruct('FileVersion', '{text}'), StringStruct('ProductVersion', '{text}')])]),
    VarFileInfo([VarStruct('Translation', [0x0804, 1200])])])'''

SETUP_INFO = '''using System.Reflection;
[assembly: AssemblyTitle("RemoteGuard {title}")]
[assembly: AssemblyProduct("RemoteGuard")]
[assembly: AssemblyVersion("{version}.0")]
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.7.2")]
static class Build {{ public const string Version = "{version}", Hash = "{hash}"; public static readonly string[] Files = {{ {files} }}; }}'''

MANIFEST = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges><requestedExecutionLevel level="requireAdministrator" uiAccess="false"/></requestedPrivileges></security></trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1"><application><supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/></application></compatibility>
  <application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>
    <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/PM</dpiAware>
    <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2, PerMonitor</dpiAwareness></windowsSettings></application>
  <dependency><dependentAssembly><assemblyIdentity type="win32" name="Microsoft.Windows.Common-Controls" version="6.0.0.0" processorArchitecture="*" publicKeyToken="6595b64144ccf1df" language="*"/></dependentAssembly></dependency>
</assembly>'''


def freeze(script, name, title, version, *options):
    info = WORK / f'{name}.txt'
    info.write_text(VERSION_INFO.format(nums=(*map(int, version.split('.')), 0), text=version, title=title), 'utf8')
    subprocess.run([
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--log-level', 'WARN', '--onedir', '--name', name, '--version-file', info,
        '--icon', HERE / 'icon.ico', '--exclude-module', 'tkinter', '--distpath', WORK / 'dist', '--workpath', WORK / 'work', '--specpath', WORK, *options, HERE / script,
    ], check=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    return WORK / 'dist' / name


def same(one, other):
    """内容是否一样。zip 里是编译过的标准库，每次编译有无关紧要的差别，只比里面有哪些"""
    if one.suffix == '.zip':
        return set(zipfile.ZipFile(one).namelist()) == set(zipfile.ZipFile(other).namelist())
    return one.read_bytes() == other.read_bytes()


def program(version):
    """界面、守护和随附的文件，绿色版就是这个文件夹"""
    folder = freeze('app.py', 'RemoteGuard', 'RemoteGuard', version, '--windowed', '--uac-admin', '--add-data', f"{HERE / 'ui.html'}{os.pathsep}.")
    # 守护用不弹窗的方式打包（--console）：出错就退出，计划任务会再拉起它。两个程序共用一份运行文件
    daemon = freeze('guard.py', 'RemoteGuard-daemon', 'RemoteGuard 守护', version, '--console')
    for file in daemon.rglob('*'):
        shared = folder / file.relative_to(daemon)
        if file.is_file() and not shared.exists():
            shared.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, shared)
        elif file.is_file() and not same(file, shared):
            sys.exit(f'界面和守护要用的 {file.name} 不一样，不能共用')
    for name in ('使用说明.html', 'LICENSE'):
        shutil.copy2(HERE.parent / name, folder)
    (folder / '源码').mkdir()
    for file in HERE.iterdir():
        if file.suffix in ('.py', '.cs', '.html', '.ico', '.txt', '.ps1'):
            shutil.copy2(file, folder / '源码')
    (folder / '_internal/第三方许可.txt').write_text(licenses(), 'utf8')
    return folder


def licenses():
    """程序里带着的开源组件，各自的许可原文"""
    parts = [f'Python {sys.version.split()[0]}\n\n' + Path(sys.base_prefix, 'LICENSE.txt').read_text('utf8', 'replace')]
    only_for_building = {'pip', 'setuptools', 'wheel', 'altgraph', 'pefile', 'pywin32-ctypes', 'packaging', 'pyinstaller-hooks-contrib'}
    for part in sorted(importlib.metadata.distributions(), key=lambda d: d.name.lower()):
        if part.name.lower() not in only_for_building:
            texts = [f.locate().read_text('utf8', 'replace') for f in part.files or () if f.name.upper().startswith(('LICENSE', 'COPYING', 'NOTICE')) and f.locate().is_file()]
            parts.append(f'{part.name} {part.version}\n\n' + ('\n\n'.join(texts) or part.metadata.get('License') or part.metadata.get('License-Expression') or ''))
    parts.append('Microsoft.Web.WebView2\n\n' + (HERE / 'WebView2-许可.txt').read_text('utf8'))        # pywebview 里带着它的组件，但没附许可
    return ('\n\n' + '=' * 78 + '\n\n').join(parts)


def compile_setup(target, title, version, files, payload=None):
    """编译 setup.cs：带上 payload 是安装程序，不带是卸载程序"""
    info, manifest = WORK / 'setup-info.cs', WORK / 'setup.manifest'
    info.write_text(SETUP_INFO.format(title=title, version=version, files=', '.join(f'"{f}"' for f in files),
                                      hash=hashlib.sha256(payload.read_bytes()).hexdigest().upper() if payload else ''), 'utf-8-sig')
    manifest.write_text(MANIFEST, 'utf8')
    references = ('System.dll', 'System.Core.dll', 'System.IO.Compression.dll', 'System.Xaml.dll', 'WindowsBase.dll', 'PresentationCore.dll', 'PresentationFramework.dll')
    done = subprocess.run([
        NET / 'csc.exe', '/nologo', '/utf8output', '/codepage:65001', '/target:winexe', '/platform:x64', '/optimize+', '/warnaserror+',
        f'/lib:{NET},{NET / "WPF"}', *(f'/reference:{r}' for r in references), f'/win32icon:{HERE / "icon.ico"}', f'/win32manifest:{manifest}',
        *([f'/resource:{payload},payload'] if payload else []), f'/out:{target}', HERE / 'setup.cs', info,
    ], capture_output=True)
    if done.returncode:
        sys.exit('安装程序编译出错：\n' + done.stdout.decode('utf8', 'replace'))


def pack(folder, target, inside=''):
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as file:
        for path in sorted(folder.rglob('*')):
            if path.is_file():
                file.write(path, inside + path.relative_to(folder).as_posix())


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors='replace')                    # 英文系统的命令行可能显示不了中文，别为这个出错
    venv = WORK / 'venv'
    if Path(sys.prefix).resolve() != venv.resolve():            # 总在自己的环境里打包，不受电脑上装了什么影响
        python = venv / 'Scripts/python.exe'
        if not python.exists():
            subprocess.run([sys.executable, '-m', 'venv', venv], check=True)
        subprocess.run([python, '-m', 'pip', 'install', '-q', '--disable-pip-version-check', '-r', HERE / 'requirements.txt'], check=True)
        return subprocess.run([python, __file__]).returncode

    if subprocess.run([sys.executable, '-B', '-m', 'unittest', 'test_guard', 'test_app'], cwd=HERE).returncode:
        return print('测试没有通过，先不打包') or 1

    sys.path.insert(0, str(HERE))
    sys.dont_write_bytecode = True
    from guard import VERSION
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)

    folder = program(VERSION)
    # 文件名用英文：GitHub 的发布页会把中文去掉
    portable, installer = OUT / f'RemoteGuard-{VERSION}-portable.zip', OUT / f'RemoteGuard-{VERSION}-setup.exe'
    pack(folder, portable, 'RemoteGuard/')

    files = [p.name for p in folder.iterdir()] + ['卸载.exe']       # 卸载时只删这些；卸载程序自己最后删
    compile_setup(folder / '卸载.exe', '卸载程序', VERSION, files)
    pack(folder, WORK / 'payload.zip')
    compile_setup(installer, '安装程序', VERSION, files, WORK / 'payload.zip')
    for file in (portable, installer):
        print(f'{file}  {file.stat().st_size / 1048576:.1f} MB')


if __name__ == '__main__':
    sys.exit(main())
