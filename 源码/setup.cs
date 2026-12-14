// RemoteGuard 的安装和卸载程序。用 Windows 自带的 C# 编译器编译（见 build.py），不需要另外装工具。
// 里面带着程序文件（payload）就是安装程序，没带就是卸载程序。
// 参数：/S 不显示界面；/D=路径 装到哪里；/name=名字 测试时用，和正式安装完全分开。
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using Microsoft.Win32;
using Path = System.IO.Path;

// 安装程序常在“下载”文件夹里、以管理员身份运行，只从系统目录加载组件，免得被旁边同名的文件顶替
[assembly: DefaultDllImportSearchPaths(DllImportSearchPath.System32)]

// ---------- 动手的部分 ----------

static class Setup
{
    public const string Exe = "RemoteGuard.exe", Daemon = "RemoteGuard-daemon.exe", Remover = "卸载.exe";
    public static string Name = "RemoteGuard";

    static string Key { get { return @"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\" + Name; } }
    static string NameArgument { get { return Name == "RemoteGuard" ? "" : " --name " + Name; } }
    public static string MenuLink { get { return Place(Environment.SpecialFolder.CommonPrograms, Name + ".lnk"); } }
    public static string DesktopLink { get { return Place(Environment.SpecialFolder.CommonDesktopDirectory, Name + ".lnk"); } }
    public static string Default { get { return Place(Environment.SpecialFolder.ProgramFiles, Name); } }
    static string Place(Environment.SpecialFolder where, string name) { return Path.Combine(Environment.GetFolderPath(where), name); }

    /// 上次安装时登记的信息，没装过返回 null
    public static string Installed(string value)
    {
        using (var key = Registry.LocalMachine.OpenSubKey(Key)) return key == null ? null : key.GetValue(value) as string;
    }

    public static bool HasGuard() { return Run("schtasks.exe", "/query /tn " + Name, 20) == 0; }

    /// 选中的文件夹里放着别的东西时，在里面另建一个，免得混在一起
    public static string Tidy(string folder)
    {
        folder = Path.GetFullPath(folder);
        bool root = Path.GetPathRoot(folder) == folder;
        if (!root) folder = folder.TrimEnd('\\');
        bool fits = !Directory.Exists(folder) || File.Exists(Path.Combine(folder, Exe)) || !Directory.EnumerateFileSystemEntries(folder).Any()
            || Path.GetFileName(folder).Equals(Name, StringComparison.OrdinalIgnoreCase);
        return fits && !root ? folder : Path.Combine(folder, Name);
    }

    /// 这台电脑或这个位置不能装的原因，能装返回 null
    public static string Problem(string folder)
    {
        if (!Environment.Is64BitOperatingSystem || Environment.OSVersion.Version < new Version(10, 0, 17134)) return "需要 64 位的 Windows 10（1803 及以后）或 11";
        string root = Path.GetPathRoot(folder);
        if (root.StartsWith(@"\\") || new DriveInfo(root).DriveType != DriveType.Fixed) return "请选这台电脑自己硬盘上的位置";
        return new DriveInfo(root).AvailableFreeSpace < 200 << 20 ? "磁盘空间不够，需要 200 MB" : null;
    }

    /// 装好返回 true；装好了但守护没能接上返回 false。出错会先恢复原样再抛异常
    public static bool Install(string folder, bool desktop, Action<double, string> report)
    {
        string problem = Problem(folder);
        if (problem != null) throw new InvalidOperationException(problem);
        string fresh = Path.Combine(folder, "~new"), old = Path.Combine(folder, "~old");
        bool created = !Directory.Exists(folder), ours = File.Exists(Path.Combine(folder, Exe)), guard = false;
        List<string> placed = new List<string>(), kept = new List<string>();
        try
        {
            Directory.CreateDirectory(folder);
            // 守护以系统身份运行这里的程序，所以不能让普通程序改它。Program Files 本来就是这样
            if (!folder.StartsWith(Place(Environment.SpecialFolder.ProgramFiles, "") + "\\", StringComparison.OrdinalIgnoreCase)) Quietly(() => Protect(folder));
            Remove(fresh);
            Remove(old);
            Unpack(fresh, report);

            report(.86, "正在接管守护");
            guard = HasGuard();                                     // 停到一半出错时，也要把它开回来
            int answer = Run(Path.Combine(fresh, Exe), "--pause" + NameArgument, 150);     // 用新程序去停，旧版本、别处的绿色版都能停
            if (answer != 0 && answer != 3) throw new InvalidOperationException("正在运行的守护停不下来");
            guard = answer == 3;
            CloseAll(folder);

            report(.92, "正在替换文件");
            Directory.CreateDirectory(old);
            foreach (string item in Directory.GetFileSystemEntries(fresh))
            {
                string name = Path.GetFileName(item), target = Path.Combine(folder, name);
                if (File.Exists(target) || Directory.Exists(target)) { Move(target, Path.Combine(old, name)); kept.Add(name); }
                Move(item, target);
                placed.Add(name);
            }
            Link(MenuLink, folder);
            if (desktop) Link(DesktopLink, folder); else File.Delete(DesktopLink);
            Register(folder);
            if (!guard) return true;
            report(.96, "正在启动守护");
            try { return Run(Path.Combine(folder, Exe), "--resume" + NameArgument, 120) == 0; }
            catch (Exception) { return false; }                     // 文件都装好了，不用为这个退回去
        }
        catch
        {
            foreach (string name in placed) Quietly(() => Remove(Path.Combine(folder, name)));
            foreach (string name in kept) Quietly(() => Move(Path.Combine(old, name), Path.Combine(folder, name)));
            if (guard) Quietly(() => { Run("schtasks.exe", "/change /enable /tn " + Name, 20); Run("schtasks.exe", "/run /tn " + Name, 20); });
            if (!ours) { Quietly(() => File.Delete(MenuLink)); Quietly(() => File.Delete(DesktopLink)); }
            if (created) Quietly(() => Remove(folder));
            throw;
        }
        finally
        {
            Quietly(() => Remove(fresh));
            Quietly(() => Remove(old));
        }
    }

    public static void Uninstall(string folder, bool data, Action<double, string> report)
    {
        report(.2, "正在关闭守护");
        string exe = Path.Combine(folder, Exe), task;
        if (File.Exists(exe)) Quietly(() => Run(exe, "--remove" + NameArgument, 150));
        if (Run("schtasks.exe", "/query /xml /tn " + Name, 20, out task) == 0 && task.IndexOf(folder + "\\", StringComparison.OrdinalIgnoreCase) >= 0)
        {
            Run("schtasks.exe", "/end /tn " + Name, 20);            // 程序坏了没关成，直接删掉任务
            Run("schtasks.exe", "/delete /f /tn " + Name, 20);
        }
        CloseAll(folder);

        report(.6, "正在删除文件");
        foreach (string name in Build.Files.Concat(new[] { "~new", "~old" })) Remove(Path.Combine(folder, name));      // 只删自己放进去的，别的文件不动
        if (Directory.Exists(folder) && !Directory.EnumerateFileSystemEntries(folder).Any()) Quietly(() => Remove(folder));
        File.Delete(MenuLink);
        File.Delete(DesktopLink);
        if (data && !HasGuard()) Remove(Place(Environment.SpecialFolder.CommonApplicationData, Name));     // 别处的绿色版还在守护时，设置要留给它
        Registry.LocalMachine.DeleteSubKeyTree(Key, false);
        report(1, "");
    }

    /// 文件夹归管理员所有，普通程序只能读。以前单独给过谁的权限也一起换掉
    static void Protect(string folder)
    {
        var rights = new DirectorySecurity();
        rights.SetSecurityDescriptorSddlForm("O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)", AccessControlSections.Owner | AccessControlSections.Access);
        Directory.SetAccessControl(folder, rights);
    }

    static void Unpack(string fresh, Action<double, string> report)
    {
        using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload"))
        {
            using (var sha = SHA256.Create())
                if (BitConverter.ToString(sha.ComputeHash(payload)).Replace("-", "") != Build.Hash) throw new InvalidDataException("安装包不完整，请重新下载");
            payload.Position = 0;
            using (var zip = new ZipArchive(payload))
            {
                double total = zip.Entries.Sum(e => e.Length), done = 0;
                foreach (var entry in zip.Entries)
                {
                    string target = Path.Combine(fresh, entry.FullName.Replace('/', '\\'));
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    using (var from = entry.Open()) using (var to = File.Create(target)) from.CopyTo(to);
                    report(.84 * (done += entry.Length) / total, "正在复制文件");
                }
            }
        }
    }

    static void Register(string folder)
    {
        string remover = "\"" + Path.Combine(folder, Remover) + "\"" + (Name == "RemoteGuard" ? "" : " /name=" + Name);
        long size = new DirectoryInfo(folder).EnumerateFiles("*", SearchOption.AllDirectories).Where(f => !f.FullName.Contains("\\~old\\")).Sum(f => f.Length);
        using (var key = Registry.LocalMachine.CreateSubKey(Key))
        {
            key.SetValue("DisplayName", Name);
            key.SetValue("DisplayVersion", Build.Version);
            key.SetValue("DisplayIcon", Path.Combine(folder, Exe));
            key.SetValue("InstallLocation", folder);
            key.SetValue("UninstallString", remover);
            key.SetValue("QuietUninstallString", remover + " /S");
            key.SetValue("EstimatedSize", (int)(size >> 10));
            key.SetValue("NoModify", 1);
            key.SetValue("NoRepair", 1);
        }
    }

    /// 关掉程序窗口（不管从哪个文件夹打开的），再结束这个文件夹里还在跑的
    static void CloseAll(string folder)
    {
        Quietly(Process.EnterDebugMode);                            // 守护以系统身份运行，不这样看不到它的路径
        foreach (Process p in new[] { Exe, Daemon }.SelectMany(name => Process.GetProcessesByName(Path.GetFileNameWithoutExtension(name))))
        {
            string path = "";
            Quietly(() => path = p.MainModule.FileName);
            bool window = p.MainWindowTitle == Name;
            if (!window && !path.StartsWith(folder + "\\", StringComparison.OrdinalIgnoreCase)) continue;
            if (window && p.CloseMainWindow() && p.WaitForExit(5000)) continue;
            Quietly(p.Kill);
            p.WaitForExit(5000);
        }
    }

    static int Run(string program, string arguments, int seconds) { string _; return Run(program, arguments, seconds, out _); }

    static int Run(string program, string arguments, int seconds, out string output)
    {
        if (!Path.IsPathRooted(program)) program = Path.Combine(Environment.SystemDirectory, program);       // 系统命令写全路径，同样是防顶替
        var info = new ProcessStartInfo(program, arguments) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, WorkingDirectory = Environment.SystemDirectory };
        using (var p = Process.Start(info))
        {
            var reading = p.StandardOutput.ReadToEndAsync();
            if (!p.WaitForExit(seconds * 1000)) { p.Kill(); throw new TimeoutException(Path.GetFileName(program) + " 没有反应"); }
            output = reading.Result;
            return p.ExitCode;
        }
    }

    // 刚关掉的程序、正在扫描的安全软件会短暂占着文件，多试几次
    static void Patiently(Action act)
    {
        for (int i = 0; ; i++)
            try { act(); return; }
            catch (Exception e) { if (i >= 20 || !(e is IOException || e is UnauthorizedAccessException)) throw; Thread.Sleep(250); }
    }

    static void Move(string from, string to) { Patiently(() => Directory.Move(from, to)); }
    static void Remove(string path) { Patiently(() => { if (Directory.Exists(path)) Directory.Delete(path, true); else if (File.Exists(path)) File.Delete(path); }); }
    static void Quietly(Action act) { try { act(); } catch (Exception) { } }

    static void Link(string file, string folder)
    {
        var link = (IShellLink)new ShellLink();
        link.SetPath(Path.Combine(folder, Exe));
        link.SetWorkingDirectory(folder);
        link.SetDescription("让 UU 远程一直连得上");
        ((IPersistFile)link).Save(file, true);
    }

    [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class ShellLink { }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
    interface IShellLink        // 用不到的只占位，顺序不能变
    {
        void GetPath(); void GetIDList(); void SetIDList(); void GetDescription();
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory();
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string folder);
        void GetArguments(); void SetArguments(); void GetHotkey(); void SetHotkey(); void GetShowCmd(); void SetShowCmd(); void GetIconLocation(); void SetIconLocation(); void SetRelativePath(); void Resolve();
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string file);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("0000010b-0000-0000-C000-000000000046")]
    interface IPersistFile
    {
        void GetClassID(); void IsDirty(); void Load();
        void Save([MarshalAs(UnmanagedType.LPWStr)] string file, bool remember);
    }
}

// ---------- 界面：圆环和配色与主程序一致，圆环就是进度条 ----------

class Screen
{
    const string Xaml = @"
<Window xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation' xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'
        Width='420' SizeToContent='Height' ResizeMode='CanMinimize' WindowStartupLocation='CenterScreen' UseLayoutRounding='True'
        FontFamily='Segoe UI Variable Text, Segoe UI, Microsoft YaHei UI' FontSize='14' Background='{DynamicResource Back}' Foreground='{DynamicResource Text}'>
  <Window.Resources>
    <Style x:Key='Solid' TargetType='Button'>
      <Setter Property='Cursor' Value='Hand'/><Setter Property='FontWeight' Value='SemiBold'/><Setter Property='Foreground' Value='{DynamicResource Back}'/>
      <Setter Property='Template'><Setter.Value><ControlTemplate TargetType='Button'>
        <Border x:Name='Box' CornerRadius='8' Background='{DynamicResource Text}'><ContentPresenter HorizontalAlignment='Center' VerticalAlignment='Center'/></Border>
        <ControlTemplate.Triggers><Trigger Property='IsMouseOver' Value='True'><Setter TargetName='Box' Property='Opacity' Value='.88'/></Trigger>
          <Trigger Property='IsPressed' Value='True'><Setter TargetName='Box' Property='Opacity' Value='.75'/></Trigger></ControlTemplate.Triggers>
      </ControlTemplate></Setter.Value></Setter></Style>
    <Style x:Key='Link' TargetType='Button'>
      <Setter Property='Cursor' Value='Hand'/><Setter Property='Foreground' Value='{DynamicResource Text}'/>
      <Setter Property='Template'><Setter.Value><ControlTemplate TargetType='Button'>
        <Border x:Name='Box' BorderThickness='0,0,0,1' BorderBrush='{DynamicResource Quiet}' Background='Transparent'><ContentPresenter/></Border>
        <ControlTemplate.Triggers><Trigger Property='IsMouseOver' Value='True'><Setter TargetName='Box' Property='BorderBrush' Value='{DynamicResource Text}'/></Trigger></ControlTemplate.Triggers>
      </ControlTemplate></Setter.Value></Setter></Style>
    <Style x:Key='Switch' TargetType='CheckBox'>
      <Setter Property='Cursor' Value='Hand'/>
      <Setter Property='Template'><Setter.Value><ControlTemplate TargetType='CheckBox'>
        <Border x:Name='Pill' Width='40' Height='22' CornerRadius='11' Background='{DynamicResource Quiet}'>
          <Ellipse x:Name='Knob' Width='16' Height='16' Margin='3' HorizontalAlignment='Left' Fill='{DynamicResource Raise}'><Ellipse.RenderTransform><TranslateTransform x:Name='Slide'/></Ellipse.RenderTransform></Ellipse></Border>
        <ControlTemplate.Triggers><Trigger Property='IsChecked' Value='True'>
          <Setter TargetName='Pill' Property='Background' Value='{DynamicResource Text}'/><Setter TargetName='Knob' Property='Fill' Value='{DynamicResource Back}'/>
          <Trigger.EnterActions><BeginStoryboard><Storyboard><DoubleAnimation Storyboard.TargetName='Slide' Storyboard.TargetProperty='X' To='18' Duration='0:0:.16'/></Storyboard></BeginStoryboard></Trigger.EnterActions>
          <Trigger.ExitActions><BeginStoryboard><Storyboard><DoubleAnimation Storyboard.TargetName='Slide' Storyboard.TargetProperty='X' To='0' Duration='0:0:.16'/></Storyboard></BeginStoryboard></Trigger.ExitActions>
        </Trigger></ControlTemplate.Triggers>
      </ControlTemplate></Setter.Value></Setter></Style>
  </Window.Resources>
  <StackPanel Margin='34,22,34,30'>
    <StackPanel x:Name='Hero'><StackPanel.RenderTransform><TranslateTransform/></StackPanel.RenderTransform>
    <Grid Width='180' Height='180'>
      <Ellipse Margin='4' Stroke='{DynamicResource Line}' StrokeThickness='10'/>
      <Path x:Name='Arc' Stroke='{DynamicResource Tone}' StrokeThickness='10'/>
      <Ellipse x:Name='Head' Width='20' Height='20' VerticalAlignment='Top' Margin='0,-1,0,0' Fill='{DynamicResource Tone}' Stroke='{DynamicResource Back}' StrokeThickness='4'/>
      <TextBlock x:Name='Word' FontFamily='Segoe UI Variable Display, Segoe UI, Microsoft YaHei UI' FontSize='30' FontWeight='SemiBold' HorizontalAlignment='Center' VerticalAlignment='Center'/>
    </Grid>
    <TextBlock x:Name='Title' FontSize='20' FontWeight='SemiBold' HorizontalAlignment='Center' Margin='0,20,0,0'/>
    <TextBlock x:Name='Line' Foreground='{DynamicResource Muted}' FontSize='13' LineHeight='20' TextAlignment='Center' TextWrapping='Wrap' Margin='0,6,0,0' MinHeight='40'/>
    </StackPanel>
    <Border x:Name='Options' BorderBrush='{DynamicResource Line}' BorderThickness='0,1,0,0' Margin='0,10,0,0' Padding='0,8,0,0'>
      <StackPanel>
        <DockPanel x:Name='Where' Height='50'>
          <Button x:Name='Change' Style='{StaticResource Link}' DockPanel.Dock='Right' VerticalAlignment='Center' Content='更改'/>
          <StackPanel VerticalAlignment='Center' Margin='0,0,18,0'><TextBlock Text='安装位置'/><TextBlock x:Name='Folder' Foreground='{DynamicResource Muted}' FontSize='12.5' TextTrimming='CharacterEllipsis'/></StackPanel>
        </DockPanel>
        <DockPanel Height='44'>
          <CheckBox x:Name='Toggle' Style='{StaticResource Switch}' DockPanel.Dock='Right' VerticalAlignment='Center'/>
          <TextBlock x:Name='Choice' VerticalAlignment='Center'/>
        </DockPanel>
      </StackPanel>
    </Border>
    <Button x:Name='Go' Style='{StaticResource Solid}' Height='40' Margin='0,14,0,0' IsDefault='True'/>
  </StackPanel>
</Window>";

    readonly Window window = (Window)XamlReader.Parse(Xaml);
    readonly bool installing;
    readonly TextBlock word, title, line;
    readonly Button go;
    readonly DispatcherTimer timer = new DispatcherTimer(DispatcherPriority.Render) { Interval = TimeSpan.FromMilliseconds(16) };
    string folder;
    double target, shown;                       // 圆环要走到哪、现在画到哪
    volatile string note = "";
    volatile Exception trouble;
    volatile bool busy, finished, joined;

    public Screen(bool installing, string folder)
    {
        this.installing = installing;
        this.folder = folder;
        word = Find<TextBlock>("Word"); title = Find<TextBlock>("Title"); line = Find<TextBlock>("Line"); go = Find<Button>("Go");
        Paint();
        window.Title = (installing ? "安装 " : "卸载 ") + Setup.Name;
        window.Closing += (s, e) => e.Cancel = busy;
        window.PreviewKeyDown += (s, e) => { if (e.Key == System.Windows.Input.Key.Escape) window.Close(); };
        timer.Tick += (s, e) => Tick();
        var toggle = Find<CheckBox>("Toggle");
        string before = Setup.Installed("DisplayVersion"), choice = installing ? "桌面快捷方式" : "同时删除设置、登录和记录";
        Find<TextBlock>("Choice").Text = choice;
        System.Windows.Automation.AutomationProperties.SetName(toggle, choice);
        word.Text = installing ? Build.Version : before ?? Build.Version;
        if (installing)
        {
            int newer = before == null ? 1 : new Version(Build.Version).CompareTo(new Version(before));
            string verb = before == null ? "安装" : newer == 0 ? "重新安装" : newer > 0 ? "更新" : "换回旧版";
            title.Text = verb + " " + Setup.Name;
            line.Text = before == null ? Setup.HasGuard() ? "守护会改用安装的这一份，设置和登录都会保留" : "让这台电脑的 UU 远程一直连得上"
                : newer == 0 ? "已经装了这个版本，设置和登录都会保留" : newer > 0 ? before + " → " + Build.Version + "，设置和登录都会保留"
                : "电脑上装的 " + before + " 比这个安装包新，一般不用换";
            go.Content = verb;
            toggle.IsChecked = before == null || File.Exists(Setup.DesktopLink);
            Find<Button>("Change").Visibility = before == null ? Visibility.Visible : Visibility.Collapsed;      // 已经装过就原地更新，不会装出两份
            Find<Button>("Change").Click += (s, e) => { string pick = FolderDialog.Show(new WindowInteropHelper(window).Handle, this.folder); if (pick != null) ShowFolder(Setup.Tidy(pick)); };
            ShowFolder(folder);
        }
        else
        {
            title.Text = "卸载 " + Setup.Name;
            line.Text = "守护会一起关闭，UU 远程本身不受影响";
            go.Content = "卸载";
            Find<DockPanel>("Where").Visibility = Visibility.Collapsed;
        }
        go.Click += Start;
        Draw(installing ? 0 : 1);
    }

    public Window Window { get { return window; } }
    T Find<T>(string name) where T : class { return (T)window.FindName(name); }
    void ShowFolder(string value) { folder = value; Find<TextBlock>("Folder").Text = value; Find<TextBlock>("Folder").ToolTip = value; }

    void Start(object sender, RoutedEventArgs e)
    {
        bool on = Find<CheckBox>("Toggle").IsChecked == true;
        busy = true; finished = false; trouble = null; target = shown = 0;
        Tone("Ok");
        Show(false);
        go.Visibility = Visibility.Hidden;
        title.Text = installing ? "正在安装" : "正在卸载";
        Action<double, string> report = (part, text) => { target = part; note = text; };
        new Thread(() =>
        {
            try { if (installing) joined = Setup.Install(folder, on, report); else Setup.Uninstall(folder, on, report); target = 1; }
            catch (Exception error) { trouble = error; }
            finished = true;
        }).Start();
        timer.Start();
    }

    void Tick()
    {
        shown = Math.Abs(target - shown) < .004 ? target : shown + (target - shown) * .16;
        Draw(installing ? shown : 1 - shown);
        line.Text = note;
        if (installing) word.Text = Math.Round(shown * 100) + "%";
        if (!finished || trouble == null && shown < 1) return;
        timer.Stop();
        busy = false;
        go.Click -= Start;
        go.Visibility = Visibility.Visible;
        if (trouble != null)
        {
            Tone("Bad");
            word.Text = "出错了";
            title.Text = installing ? "没有装成功" : "没有卸载干净";
            line.Text = Program.Explain(trouble) + (installing ? "。已经恢复原样" : "");
            go.Content = "重试";
            Show(true);
            go.Click += Start;
        }
        else if (installing)
        {
            Program.Only.Dispose();                                 // 装完了，别挡住下一个安装程序
            bool guard = Setup.HasGuard();
            word.Text = "完成";
            word.Foreground = (Brush)window.Resources["Tone"];
            title.Text = "装好了";
            line.Text = !joined ? "但守护没有启动成功，打开程序看看" : guard ? "守护已经换成这一份，正在运行" : "打开后按提示登录，再开启守护";
            go.Content = "打开 " + Setup.Name;
            go.Click += (s, e) => { Process.Start(new ProcessStartInfo(Path.Combine(folder, Setup.Exe), Setup.Name == "RemoteGuard" ? "" : "--name " + Setup.Name) { WorkingDirectory = folder }); window.Close(); };
        }
        else
        {
            Tone("Quiet");
            word.Text = "完成";
            title.Text = "已经卸载";
            line.Text = Find<CheckBox>("Toggle").IsChecked == true ? "设置、登录和记录都删掉了" : "设置和登录还留着，重新安装就能接着用";
            go.Content = "关闭";
            go.Click += (s, e) => window.Close();
        }
        go.Focus();
    }

    /// 选项收起来以后，圆环和文字滑到中间
    void Show(bool options)
    {
        var panel = Find<Border>("Options");
        panel.Visibility = options ? Visibility.Visible : Visibility.Hidden;
        Find<StackPanel>("Hero").RenderTransform.BeginAnimation(TranslateTransform.YProperty,
            new DoubleAnimation(options ? 0 : panel.ActualHeight / 2, TimeSpan.FromMilliseconds(350)) { EasingFunction = new CubicEase() });
    }

    void Draw(double part)
    {
        const double c = 90, r = 81;
        double angle = Math.Min(part, .9999) * 2 * Math.PI;
        var figure = new PathFigure { StartPoint = new Point(c, c - r) };
        figure.Segments.Add(new ArcSegment(new Point(c + r * Math.Sin(angle), c - r * Math.Cos(angle)), new Size(r, r), 0, part > .5, SweepDirection.Clockwise, true));
        Find<System.Windows.Shapes.Path>("Arc").Data = new PathGeometry(new[] { figure });
        Find<System.Windows.Shapes.Ellipse>("Head").RenderTransform = new RotateTransform(part * 360, 10, c + 1);
    }

    void Tone(string name) { window.Resources["Tone"] = window.Resources[name]; }

    void Paint()
    {
        object light = Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme", 1);
        bool dark = light is int && (int)light == 0;
        string[] names = { "Back", "Raise", "Text", "Muted", "Line", "Quiet", "Ok", "Bad" };
        string[] colors = (dark ? "#13171c #1a2027 #e7ebef #8f9aa6 #2a323b #414c57 #46c48e #f0765f" : "#f3f5f7 #ffffff #18202a #626d79 #dfe4e9 #c3cbd3 #17935f #cb4029").Split(' ');
        for (int i = 0; i < names.Length; i++) window.Resources[names[i]] = new BrushConverter().ConvertFromString(colors[i]);
        Tone("Ok");
        IntPtr handle = new WindowInteropHelper(window).EnsureHandle();
        int on = dark ? 1 : 0, back = dark ? 0x1C1713 : 0xF7F5F3;
        DwmSetWindowAttribute(handle, 20, ref on, 4);               // 标题栏和界面同色
        DwmSetWindowAttribute(handle, 35, ref back, 4);
    }

    [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);
}

/// 系统的新式选文件夹窗口
static class FolderDialog
{
    public static string Show(IntPtr owner, string start)
    {
        var dialog = (IFileDialog)new FileOpenDialog();
        dialog.SetOptions(0x20 | 0x40);                             // 选文件夹；只要真实路径
        dialog.SetTitle("装到哪个文件夹");
        IShellItem item;
        Guid kind = typeof(IShellItem).GUID;
        while (start != null && !Directory.Exists(start)) start = Path.GetDirectoryName(start);
        if (start != null && SHCreateItemFromParsingName(start, IntPtr.Zero, ref kind, out item) == 0) dialog.SetFolder(item);
        if (dialog.Show(owner) != 0) return null;
        string path;
        dialog.GetResult(out item);
        item.GetDisplayName(0x80058000, out path);
        return path;
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)] static extern int SHCreateItemFromParsingName(string path, IntPtr context, ref Guid kind, out IShellItem item);
    [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")] class FileOpenDialog { }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("42f85136-db7e-439c-85f1-e4075d135fc8")]
    interface IFileDialog
    {
        [PreserveSig] int Show(IntPtr owner);
        void SetFileTypes(); void SetFileTypeIndex(); void GetFileTypeIndex(); void Advise(); void Unadvise();
        void SetOptions(uint options);
        void GetOptions(); void SetDefaultFolder();
        void SetFolder(IShellItem item);
        void GetFolder(); void GetCurrentSelection(); void SetFileName(); void GetFileName();
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string text);
        void SetOkButtonLabel(); void SetFileNameLabel();
        void GetResult(out IShellItem item);
    }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")]
    interface IShellItem
    {
        void BindToHandler(); void GetParent();
        void GetDisplayName(uint kind, [MarshalAs(UnmanagedType.LPWStr)] out string name);
    }
}

// ---------- 入口 ----------

static class Program
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool MoveFileEx(string from, string to, int flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindow(string kind, string title);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr window);
    public static Mutex Only;

    [STAThread]
    static int Main(string[] args)
    {
        string self = Assembly.GetExecutingAssembly().Location, name = Option(args, "/name=");
        if (name != null && Regex.IsMatch(name, "^[A-Za-z0-9]+$")) Setup.Name = name;
        bool installing = Assembly.GetExecutingAssembly().GetManifestResourceInfo("payload") != null, quiet = args.Contains("/S", StringComparer.OrdinalIgnoreCase);
        string folder = Option(args, "/from=");
        if (installing) folder = Setup.Installed("InstallLocation") ?? Setup.Tidy(Option(args, "/D=") ?? Setup.Default);
        else if (folder == null)
        {
            // 自己也在要删的文件夹里，先复制到临时文件夹再从那里运行
            string place = Path.Combine(Path.GetTempPath(), Setup.Name + "-卸载-" + Process.GetCurrentProcess().Id), copy = Path.Combine(place, Setup.Remover);
            Directory.CreateDirectory(place);
            File.Copy(self, copy, true);
            Process.Start(new ProcessStartInfo(copy, string.Join(" ", args) + " \"/from=" + Path.GetDirectoryName(self) + "\"") { UseShellExecute = false, WorkingDirectory = Path.GetTempPath() });
            return 0;
        }
        else { MoveFileEx(self, null, 4); MoveFileEx(Path.GetDirectoryName(self), null, 4); }       // 临时的这一份，下次开机时删掉

        bool first;
        using (Only = new Mutex(true, @"Global\" + Setup.Name + ".Setup", out first))
        {
            if (!first)                                             // 已经开着一个，把它叫到前面
            {
                foreach (string title in new[] { "安装 ", "卸载 " }) SetForegroundWindow(FindWindow(null, title + Setup.Name));
                return 5;
            }
            if (!quiet) { new Application().Run(new Screen(installing, folder).Window); return 0; }
            try
            {
                if (installing) return Setup.Install(folder, File.Exists(Setup.DesktopLink), (part, text) => { }) ? 0 : 4;
                Setup.Uninstall(folder, args.Contains("/data", StringComparer.OrdinalIgnoreCase), (part, text) => { });
                return 0;
            }
            catch (Exception error)
            {
                File.WriteAllText(Path.Combine(Path.GetTempPath(), Setup.Name + "-安装出错.txt"), Explain(error) + "\r\n\r\n" + error);
                return 1;
            }
        }
    }

    static string Option(string[] args, string start)
    {
        string found = args.FirstOrDefault(a => a.StartsWith(start, StringComparison.OrdinalIgnoreCase));
        return found == null ? null : found.Substring(start.Length);
    }

    public static string Explain(Exception error)
    {
        int code = error.HResult & 0xFFFF;
        if (error is UnauthorizedAccessException) return "文件写不进去，可能被安全软件拦住了";
        if (error is Win32Exception) return "新程序运行不了，可能被安全软件拦住了";
        if (error is IOException && (code == 5 || code == 32 || code == 33)) return "有文件正在被别的程序占用，过一会儿再试";
        if (error is IOException && (code == 39 || code == 112)) return "磁盘空间不够";
        return error.Message.TrimEnd('。', '.');
    }
}
