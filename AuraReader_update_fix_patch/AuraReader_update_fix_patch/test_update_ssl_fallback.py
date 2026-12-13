"""The updater must still download when Python's certificate check fails
(CERTIFICATE_VERIFY_FAILED on locked-down PCs): it falls back to Windows' own
PowerShell / curl.exe. Logic test only - no real network, no real PowerShell."""
import os, sys, types, re, ssl, hashlib, threading, time, urllib.error, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)
wx = types.ModuleType("wx")
for n in ("YES", "NO", "YES_NO", "ICON_INFORMATION", "ICON_WARNING", "OK", "PD_APP_MODAL", "PD_CAN_ABORT", "PD_ELAPSED_TIME", "PD_AUTO_HIDE"):
    setattr(wx, n, 0)
wx.CallAfter = lambda fn, *a: fn(*a); wx.CallLater = lambda *a, **k: None
wx.MessageBox = lambda *a, **k: 2
sys.modules["wx"] = wx
import update_checker as u

payload = b"MZ" + os.urandom(50_000); digest = hashlib.sha256(payload).hexdigest()
URL = "https://github.com/IndranilKesh/AuraReader/releases/latest/download/AuraReader-Setup.exe"
ssl_error = urllib.error.URLError(ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"))

def python_path_fails(*a, **k): raise ssl_error
u._download_with_python = python_path_fails

launched = []
class Fake:
    """Pretends to be PowerShell / curl: writes the payload where the command says."""
    calls = []; missing = set(); fail = set(); slow = False
    def __init__(self, command, **kw):
        tool = command[0].replace("\\", "/").split("/")[-1].lower()
        Fake.calls.append(tool)
        if tool in Fake.missing: raise FileNotFoundError(tool)
        if "powershell" in tool: out = re.search(r"-OutFile '(.*)'$", command[-1]).group(1).replace("''", "'")
        else: out = command[command.index("-o") + 1]
        self.out, self.tool, self.n = out, tool, 0
        self.returncode = 1 if tool in Fake.fail else 0
        if tool not in Fake.fail: open(out, "wb").write(payload)
    def poll(self):
        self.n += 1
        return None if (self.n < 3 or Fake.slow) else self.returncode
    def terminate(self): Fake.slow = False
    def wait(self, timeout=None): return self.returncode
    def communicate(self): return (b"", b"boom from " + self.tool.encode() if self.returncode else b"")
u.subprocess.Popen = Fake
u.shutil.which = lambda name: r"C:\Windows\System32\curl.exe" if name.startswith("curl") else None

folder = tempfile.mkdtemp(); dest = os.path.join(folder, "AuraReader-Setup-test.exe")
noop = lambda d, t: None

# 1. certificate failure -> PowerShell takes over, file verified by hash
Fake.calls.clear(); got = u._download_installer(URL, dest, noop, threading.Event(), len(payload))
print("1 ssl failure -> PowerShell fallback:", got == digest, Fake.calls, "| file ok:", os.path.getsize(dest) == len(payload))

# 2. PowerShell unavailable (locked down) -> curl.exe
os.remove(dest); Fake.calls.clear(); Fake.missing = {"powershell.exe"}
got = u._download_installer(URL, dest, noop, threading.Event()); print("2 no PowerShell -> curl:", got == digest, Fake.calls)

# 3. both fail -> one clear error that mentions both attempts
Fake.missing = set(); Fake.fail = {"powershell.exe", "curl.exe"}; Fake.calls.clear()
try: u._download_installer(URL, dest, noop, threading.Event()); print("3 FAIL: no error")
except RuntimeError as e: print("3 both fail -> error mentions both:", "CERTIFICATE_VERIFY_FAILED" in str(e) and "second try" in str(e), Fake.calls)
Fake.fail = set()

# 4. cancel while the Windows tool runs
Fake.slow = True; ev = threading.Event(); threading.Timer(0.5, ev.set).start()
try: u._download_installer(URL, dest, noop, ev); print("4 FAIL: not cancelled")
except u._Cancelled: print("4 cancel during fallback: ok")
Fake.slow = False

# 5. untrusted address is refused by the Windows path
try: u._download_with_windows("https://evil.example.com/a.exe", dest, noop, threading.Event()); print("5 FAIL")
except RuntimeError as e: print("5 untrusted address refused: ok")
try: u._download_with_windows("https://github.com/x'; calc; '", dest, noop, threading.Event()); print("5b FAIL")
except RuntimeError: print("5b quote in address refused: ok")

# 6. whole flow: SSL failure, fallback, checksum OK -> installer started
class PD:
    def __init__(s, *a, **k): pass
    def Update(s, p, m=""): return (True, False)
    def Pulse(s, m=""): return (True, False)
    def Destroy(s): pass
wx.ProgressDialog = PD
class Shell32:
    def ShellExecuteW(self, *a): launched.append(a[3]); return 42
u.ctypes = types.SimpleNamespace(windll=types.SimpleNamespace(shell32=Shell32()))
class Parent:
    def announce(s, m): pass
    def Close(s): pass
    def _force_real_foreground(s): pass
info = dict(latest_version="9.9.9", installer_url=URL, installer_sha256=digest, installer_size=len(payload), download_url=URL)
Fake.calls.clear(); u._start_auto_update(Parent(), info); time.sleep(2)
print("6 full update after ssl failure -> installer launched:", bool(launched), launched[:1])

# 7. certificate trust: Windows/system store AND certifi roots
ctx = u._ssl_context(); print("7 ssl context ok, verify mode:", ctx.verify_mode == ssl.CERT_REQUIRED, "| roots loaded:", ctx.cert_store_stats().get("x509_ca", 0))
