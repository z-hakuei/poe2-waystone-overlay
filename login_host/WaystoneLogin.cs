using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace WaystoneLogin
{
    static class Program
    {
        [STAThread]
        static int Main(string[] args)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            string url = "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast";
            string profile = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "WaystoneOverlay", "webview2-login");
            string resultPath = "";
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--url" && i + 1 < args.Length) url = args[++i];
                if (args[i] == "--profile" && i + 1 < args.Length) profile = args[++i];
                if (args[i] == "--out" && i + 1 < args.Length) resultPath = args[++i];
            }
            LoginForm form = new LoginForm(url, profile, resultPath);
            Application.Run(form);
            return form.ExitCode;
        }
    }

    public class LoginForm : Form
    {
        private readonly WebView2 web = new WebView2();
        private readonly Label status = new Label();
        private readonly Button confirm = new Button();
        private readonly Timer timer = new Timer();
        private readonly string url;
        private readonly string profile;
        private readonly string resultPath;
        private bool initialized;
        private bool finished;
        private bool checking;
        private readonly DateTime started = DateTime.UtcNow;
        public int ExitCode = 2;

        private const string LoginCheckScript = @"
(function(){
  try {
    var links = Array.prototype.slice.call(document.querySelectorAll('a'));
    var loggedIn = links.some(function(a){
      var s = (((a.innerText || '') + ' ' + (a.getAttribute('href') || '')).toLowerCase());
      return s.indexOf('logout') >= 0 || s.indexOf('log out') >= 0 || s.indexOf('登出') >= 0 || s.indexOf('注销') >= 0;
    });
    var pw = document.querySelectorAll('input[type=password]').length;
    return loggedIn && pw === 0;
  } catch (e) { return false; }
})()";

        public LoginForm(string url, string profile, string resultPath)
        {
            this.url = url;
            this.profile = profile;
            this.resultPath = resultPath;
            Text = "交易站登录 — 换界石悬浮查价";
            Width = 1020;
            Height = 800;
            MinimumSize = new Size(760, 560);
            StartPosition = FormStartPosition.CenterScreen;
            TopMost = true;

            Panel top = new Panel();
            top.Dock = DockStyle.Top;
            top.Height = 54;
            top.Padding = new Padding(12, 8, 12, 8);
            status.Dock = DockStyle.Fill;
            status.TextAlign = ContentAlignment.MiddleLeft;
            status.Text = "请在下面登录 pathofexile.com 的 PoE 账号；登录成功后会自动完成，不用关闭窗口。";
            status.Font = new Font("Microsoft YaHei UI", 9.5F);
            status.AutoEllipsis = true;
            confirm.Text = "我已登录，完成";
            confirm.Dock = DockStyle.Right;
            confirm.Width = 150;
            confirm.Enabled = false;
            confirm.Click += OnConfirmClick;
            top.Controls.Add(status);
            top.Controls.Add(confirm);

            web.Dock = DockStyle.Fill;
            Controls.Add(web);
            Controls.Add(top);
            Shown += OnShown;
            FormClosed += OnFormClosed;
            timer.Interval = 700;
            timer.Tick += OnTimerTick;
        }

        private async void OnShown(object sender, EventArgs e)
        {
            try
            {
                Directory.CreateDirectory(profile);
                CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, profile, null);
                await web.EnsureCoreWebView2Async(env);
                web.CoreWebView2.Settings.AreDevToolsEnabled = false;
                web.CoreWebView2.Settings.IsStatusBarEnabled = false;
                web.CoreWebView2.NewWindowRequested += delegate(object s2, CoreWebView2NewWindowRequestedEventArgs ev)
                {
                    ev.Handled = true;
                    try { web.CoreWebView2.Navigate(ev.Uri); } catch { }
                };
                initialized = true;
                web.CoreWebView2.Navigate(url);
                WriteResult("WAITING");
                timer.Start();
            }
            catch (Exception ex)
            {
                status.Text = "无法启动内嵌登录窗口：" + ex.Message;
                WriteResult("ERROR:" + Convert.ToBase64String(Encoding.UTF8.GetBytes(ex.ToString())));
                Console.WriteLine("WAYSTONE_LOGIN_ERROR " + Convert.ToBase64String(Encoding.UTF8.GetBytes(ex.ToString())));
                ExitCode = 4;
                finished = true;
                Close();
            }
        }

        private async void OnTimerTick(object sender, EventArgs e)
        {
            await CheckAsync();
        }

        private async Task CheckAsync()
        {
            if (!initialized || finished || checking) return;
            checking = true;
            try
            {
                string token = await GetSessionCookieAsync();
                if (!string.IsNullOrEmpty(token)) confirm.Enabled = true;
                string state = "";
                try { state = await web.CoreWebView2.ExecuteScriptAsync(LoginCheckScript); }
                catch { }
                if (!string.IsNullOrEmpty(token) && state == "true")
                {
                    Finish(token);
                    return;
                }
            }
            catch (Exception ex)
            {
                if (!finished) status.Text = "检查登录状态时出错：" + ex.Message;
            }
            finally
            {
                checking = false;
            }
            if (!finished && (DateTime.UtcNow - started).TotalMinutes > 12)
            {
                status.Text = "等待登录超时，可以重新打开登录窗口。";
                timer.Stop();
                WriteResult("TIMEOUT");
                Console.WriteLine("WAYSTONE_LOGIN_TIMEOUT");
                ExitCode = 3;
                finished = true;
                Close();
            }
        }

        private async Task<string> GetSessionCookieAsync()
        {
            List<CoreWebView2Cookie> cookies = await web.CoreWebView2.CookieManager.GetCookiesAsync("https://www.pathofexile.com");
            foreach (CoreWebView2Cookie c in cookies)
            {
                if (c.Name == "POESESSID" && !string.IsNullOrEmpty(c.Value)) return c.Value;
            }
            return "";
        }

        private async void OnConfirmClick(object sender, EventArgs e)
        {
            if (finished) return;
            try
            {
                string token = await GetSessionCookieAsync();
                if (string.IsNullOrEmpty(token))
                {
                    status.Text = "还没拿到 POESESSID：请先在页面里完成登录。";
                    return;
                }
                Finish(token);
            }
            catch (Exception ex)
            {
                status.Text = "读取登录 Cookie 失败：" + ex.Message;
            }
        }

        private void Finish(string token)
        {
            if (finished) return;
            finished = true;
            timer.Stop();
            ExitCode = 0;
            WriteResult("OK:" + token);
            Console.WriteLine("WAYSTONE_LOGIN_OK " + Convert.ToBase64String(Encoding.UTF8.GetBytes(token)));
            Close();
        }

        private void OnFormClosed(object sender, FormClosedEventArgs e)
        {
            timer.Stop();
            if (!finished)
            {
                WriteResult("CANCELLED");
                Console.WriteLine("WAYSTONE_LOGIN_CANCELLED");
            }
        }

        private void WriteResult(string text)
        {
            if (string.IsNullOrEmpty(resultPath)) return;
            try
            {
                string dir = Path.GetDirectoryName(resultPath);
                if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                File.WriteAllText(resultPath, text, new UTF8Encoding(false));
            }
            catch { }
        }
    }
}
