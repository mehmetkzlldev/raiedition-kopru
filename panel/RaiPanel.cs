// RaiEdition Köprü paneli: Edge yerine kendi çerçevesiz penceresi (WebView2).
// Derleme: panel\derle.ps1  (C# 5, .NET Framework 4.8 - Windows'ta hazır gelir)
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: System.Reflection.AssemblyTitle("RaiEdition Köprü Paneli")]
[assembly: System.Reflection.AssemblyProduct("RaiEdition Köprü")]
[assembly: System.Reflection.AssemblyVersion("3.0.0.0")]

static class Program
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindow(string cls, string title);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int cmd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr v);

    [STAThread]
    static void Main(string[] args)
    {
        bool created;
        using (var mx = new Mutex(true, "RaiEditionPanel", out created))
        {
            if (!created)
            {   // zaten açık: öne getir
                IntPtr h = FindWindow(null, PanelForm.TITLE);
                if (h != IntPtr.Zero) { if (IsIconic(h)) ShowWindow(h, 9); SetForegroundWindow(h); }
                return;
            }
            try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { }  // PER_MONITOR_AWARE_V2
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new PanelForm(args.Length > 0 ? args[0] : "http://127.0.0.1:8880/"));
        }
    }
}

class PanelForm : Form
{
    public const string TITLE = "RaiEdition Köprü";
    const int WM_NCCALCSIZE = 0x83, WM_NCHITTEST = 0x84, WM_NCLBUTTONDOWN = 0xA1, WM_DPICHANGED = 0x02E0;
    const int HTCLIENT = 1, HTCAPTION = 2, HTLEFT = 10, HTRIGHT = 11, HTTOP = 12, HTTOPLEFT = 13, HTTOPRIGHT = 14,
              HTBOTTOM = 15, HTBOTTOMLEFT = 16, HTBOTTOMRIGHT = 17;

    [DllImport("user32.dll")] static extern bool ReleaseCapture();
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr h, int msg, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern int GetSystemMetricsForDpi(int idx, uint dpi);
    [DllImport("user32.dll")] static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr h, int attr, ref int val, int size);

    [StructLayout(LayoutKind.Sequential)] struct RECT { public int L, T, R, B; }
    [StructLayout(LayoutKind.Sequential)] struct NCCALCSIZE_PARAMS { public RECT r0, r1, r2; public IntPtr pos; }

    readonly WebView2 wv = new WebView2();
    readonly string url;
    readonly string stateFile;
    readonly Color bg = Color.FromArgb(5, 5, 6);

    public PanelForm(string url)
    {
        this.url = url;
        string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RaiEdition");
        Directory.CreateDirectory(dir);
        stateFile = Path.Combine(dir, "pencere.txt");

        Text = TITLE;
        BackColor = bg;
        FormBorderStyle = FormBorderStyle.Sizable;  // çerçeve kalır (gölge, kenar, ekrana yapışma); başlık WM_NCCALCSIZE ile gizlenir
        StartPosition = FormStartPosition.Manual;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        float s = DeviceDpi / 96f;
        MinimumSize = new Size((int)(760 * s), (int)(520 * s));
        RestoreBounds_(s);

        wv.Dock = DockStyle.Fill;
        wv.DefaultBackgroundColor = bg;
        Controls.Add(wv);
        ApplyPadding();
        Load += OnLoad;
        Resize += delegate { ApplyPadding(); };
        FormClosing += delegate { SaveBounds(); };
    }

    void RestoreBounds_(float s)
    {
        Rectangle wa = Screen.PrimaryScreen.WorkingArea;
        Rectangle r = new Rectangle(0, 0, (int)(980 * s), (int)(676 * s));
        r.X = wa.X + (wa.Width - r.Width) / 2; r.Y = wa.Y + (wa.Height - r.Height) / 2;
        bool max = false;
        try
        {
            string[] p = File.ReadAllText(stateFile).Split(',');
            Rectangle saved = new Rectangle(int.Parse(p[0]), int.Parse(p[1]), int.Parse(p[2]), int.Parse(p[3]));
            foreach (Screen sc in Screen.AllScreens)
                if (sc.WorkingArea.IntersectsWith(new Rectangle(saved.X + 40, saved.Y + 10, Math.Max(1, saved.Width - 80), 30))) { r = saved; break; }
            max = p.Length > 4 && p[4] == "1";
        }
        catch { }
        Bounds = r;
        if (max) WindowState = FormWindowState.Maximized;
    }

    void SaveBounds()
    {
        try
        {
            Rectangle r = WindowState == FormWindowState.Normal ? Bounds : RestoreBounds;
            File.WriteAllText(stateFile, r.X + "," + r.Y + "," + r.Width + "," + r.Height + "," + (WindowState == FormWindowState.Maximized ? "1" : "0"));
        }
        catch { }
    }

    int Edge { get { return (int)(6 * DeviceDpi / 96f); } }

    void ApplyPadding()
    {   // kenarda ince bir şerit WebView2'nin dışında kalır: oradan pencere boyutlanır
        int e = WindowState == FormWindowState.Maximized ? 0 : Edge;
        Padding = new Padding(e, e, e, e);
    }

    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        int round = 2, dark = 1, caption = 0x00060505;
        DwmSetWindowAttribute(Handle, 33, ref round, 4);   // Win11 yuvarlak köşe
        DwmSetWindowAttribute(Handle, 20, ref dark, 4);    // koyu çerçeve
        DwmSetWindowAttribute(Handle, 34, ref caption, 4); // kenar rengi: neredeyse siyah
        SetWindowPos(Handle, IntPtr.Zero, 0, 0, 0, 0, 0x0027); // SWP_FRAMECHANGED|NOMOVE|NOSIZE|NOZORDER
    }

    async void OnLoad(object sender, EventArgs e)
    {
        try
        {
            string data = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RaiEdition", "WebView2");
            var env = await CoreWebView2Environment.CreateAsync(null, data, new CoreWebView2EnvironmentOptions("--disable-background-networking"));
            await wv.EnsureCoreWebView2Async(env);
            var st = wv.CoreWebView2.Settings;
            st.AreDevToolsEnabled = false;
            st.IsStatusBarEnabled = false;
            st.IsZoomControlEnabled = false;
            st.AreDefaultContextMenusEnabled = false;
            st.IsPasswordAutosaveEnabled = false;
            st.IsGeneralAutofillEnabled = false;
            wv.CoreWebView2.WebMessageReceived += OnMessage;
            wv.CoreWebView2.NewWindowRequested += delegate (object o, CoreWebView2NewWindowRequestedEventArgs a)
            {
                a.Handled = true;
                try { Process.Start(new ProcessStartInfo(a.Uri) { UseShellExecute = true }); } catch { }
            };
            wv.CoreWebView2.DocumentTitleChanged += delegate { };
            wv.CoreWebView2.Navigate(url);
        }
        catch (Exception ex)
        {
            MessageBox.Show(this, "Panel penceresi açılamadı:\n" + ex.Message, TITLE, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            Close();
        }
    }

    void OnMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
    {
        string m;
        try { m = e.TryGetWebMessageAsString(); } catch { return; }
        switch (m)
        {
            case "drag":
                if (WindowState == FormWindowState.Maximized) return;
                ReleaseCapture();
                SendMessage(Handle, WM_NCLBUTTONDOWN, new IntPtr(HTCAPTION), IntPtr.Zero);
                break;
            case "min": WindowState = FormWindowState.Minimized; break;
            case "max": WindowState = WindowState == FormWindowState.Maximized ? FormWindowState.Normal : FormWindowState.Maximized; break;
            case "close": Close(); break;
        }
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == WM_NCCALCSIZE && m.WParam != IntPtr.Zero)
        {   // başlık çubuğu ve kenar yok: bütün pencere içerik. Büyütülünce ekran dışına taşan kenarı içeri al.
            if (WindowState == FormWindowState.Maximized)
            {
                var p = (NCCALCSIZE_PARAMS)Marshal.PtrToStructure(m.LParam, typeof(NCCALCSIZE_PARAMS));
                uint dpi = GetDpiForWindow(Handle);
                int f = GetSystemMetricsForDpi(32, dpi) + GetSystemMetricsForDpi(92, dpi); // SM_CXSIZEFRAME + SM_CXPADDEDBORDER
                p.r0.L += f; p.r0.T += f; p.r0.R -= f; p.r0.B -= f;
                Marshal.StructureToPtr(p, m.LParam, false);
            }
            m.Result = IntPtr.Zero;
            return;
        }
        if (m.Msg == WM_NCHITTEST && WindowState == FormWindowState.Normal)
        {
            long lp = m.LParam.ToInt64();
            Point pt = PointToClient(new Point((short)(lp & 0xFFFF), (short)((lp >> 16) & 0xFFFF)));
            int e = Edge, w = ClientSize.Width, h = ClientSize.Height;
            bool l = pt.X < e, r = pt.X >= w - e, t = pt.Y < e, b = pt.Y >= h - e;
            int hit = t && l ? HTTOPLEFT : t && r ? HTTOPRIGHT : b && l ? HTBOTTOMLEFT : b && r ? HTBOTTOMRIGHT
                    : l ? HTLEFT : r ? HTRIGHT : t ? HTTOP : b ? HTBOTTOM : HTCLIENT;
            m.Result = new IntPtr(hit);
            return;
        }
        if (m.Msg == WM_DPICHANGED)
        {
            var r = (RECT)Marshal.PtrToStructure(m.LParam, typeof(RECT));
            Bounds = new Rectangle(r.L, r.T, r.R - r.L, r.B - r.T);
            m.Result = IntPtr.Zero;
            return;
        }
        base.WndProc(ref m);
    }
}
