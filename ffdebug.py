#!/usr/bin/env python3
"""Debug Firefox userChrome.css and userContent.css over Marionette.

    ./ffdebug.py launch                      # start Firefox, load sheets, auto-reload on save
    ./ffdebug.py state                       # show or toggle density, uc.*, theme, size
    ./ffdebug.py rules '#nav-bar' --prop pad # matching CSS rules in cascade order
    ./ffdebug.py vars :root toolbar          # list computed CSS custom properties
    ./ffdebug.py inspect '#nav-bar' '#urlbar'
    ./ffdebug.py ui urlbar                   # open urlbar/appmenu/customize or lock :hover
    ./ffdebug.py shot ui.png                 # screenshot chrome, element, or active tab
    ./ffdebug.py check                       # validate sheets with Firefox's CSS parser
    ./ffdebug.py toolbox                     # open Firefox's Browser Toolbox
    ./ffdebug.py stop
"""
import argparse
import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.abspath(__file__))
PROFILE = os.path.join(REPO, "debugprofile")
CHROME_SHEET = os.path.join(REPO, "chrome", "userChrome.css")
CONTENT_SHEET = os.path.join(REPO, "chrome", "userContent.css")
PIDFILE = os.path.join(PROFILE, "ffdebug.pid")

HOST = "127.0.0.1"
PORT = int(os.environ.get("FFDEBUG_PORT", "2828"))

BINARIES = (
    ("firefox-developer-edition", "Firefox Developer Edition.app"),
    ("firefox", "Firefox.app"),
    ("firefox-nightly", "Firefox Nightly.app"),
    ("firefox-esr", "Firefox ESR.app"),
)
APP_DIRS = ("/Applications", os.path.expanduser("~/Applications"))
BUNDLE_EXE = "Contents/MacOS/firefox"

DENSITIES = {"normal": 0, "compact": 1, "touch": 2}
DENSITY_NAMES = {v: k for k, v in DENSITIES.items()}

THEMES = {
    "system": "default-theme@mozilla.org",
    "light": "firefox-compact-light@mozilla.org",
    "dark": "firefox-compact-dark@mozilla.org",
}
THEME_NAMES = {v: k for k, v in THEMES.items()}

PREFS = {
    "marionette.port": PORT,
    # Quiet startup: no onboarding, telemetry, updates, or session restore.
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.aboutwelcome.enabled": False,
    "browser.startup.page": 0,
    "browser.startup.homepage": "about:blank",
    "browser.newtabpage.enabled": False,
    "browser.warnOnQuit": False,
    "browser.tabs.warnOnClose": False,
    "browser.sessionstore.resume_from_crash": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "datareporting.policy.firstRunURL": "",
    "datareporting.healthreport.uploadEnabled": False,
    "toolkit.telemetry.reportingpolicy.firstRun": False,
    "app.update.auto": False,
    "app.update.checkInstallTime": False,
    "extensions.pocket.enabled": False,
    # Always-on theme debugging affordances.
    "browser.compactmode.show": True,
    "devtools.chrome.enabled": True,
    "devtools.debugger.remote-enabled": True,
    "devtools.debugger.prompt-connection": False,
    "layout.css.report_errors": True,
}


# --- Marionette ------------------------------------------------------------

class Marionette:
    def __init__(self, port=PORT, timeout=30, context="chrome", window=None, retries=30):
        last_err = None
        for attempt in range(retries):
            sock = None
            try:
                sock = socket.create_connection((HOST, port), timeout=timeout)
                self.sock = sock
                self.buf = b""
                self.msgid = 0
                self._read()  # Handshake.
                self.cmd("WebDriver:NewSession", {"capabilities": {}})
                self.cmd("Marionette:SetContext", {"value": context})
                if window is not None:
                    self._select_window(window, context)
                return
            except ConnectionRefusedError:
                if sock:
                    sock.close()
                sys.exit(f"no Marionette on {HOST}:{port} -- run './ffdebug.py launch' first")
            except ConnectionError as e:
                if sock:
                    sock.close()
                last_err = e
                # Marionette allows one session at a time; wait briefly if busy.
                if attempt + 1 < retries:
                    time.sleep(0.1)
            except OSError:
                if sock:
                    sock.close()
                sys.exit(f"no Marionette on {HOST}:{port} -- run './ffdebug.py launch' first")
        sys.exit(f"Marionette is busy -- another client holds the session ({last_err})")

    def _select_window(self, target, original_context):
        if original_context != "chrome":
            self.cmd("Marionette:SetContext", {"value": "chrome"})
        handles = self.cmd("WebDriver:GetWindowHandles")
        chosen = None
        if target == "last":
            chosen = handles[-1] if handles else None
        elif target == "private":
            for h in handles:
                self.cmd("WebDriver:SwitchToWindow", {"handle": h})
                if self.js("return document.documentElement.getAttribute('privatebrowsingmode') === 'temporary';"):
                    chosen = h
                    break
            if chosen is None:
                sys.exit("no private browser window found -- run './ffdebug.py window --private' first")
        else:
            try:
                idx = int(target)
                chosen = handles[idx]
            except (ValueError, IndexError):
                sys.exit(f"invalid window {target!r} (have {len(handles)} window(s))")
        if chosen is not None:
            self.cmd("WebDriver:SwitchToWindow", {"handle": chosen})
        if original_context != "chrome":
            self.cmd("Marionette:SetContext", {"value": original_context})

    def _recv(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("Marionette closed the connection")
        return chunk

    def _read(self):
        while b":" not in self.buf:
            self.buf += self._recv()
        n, _, rest = self.buf.partition(b":")
        n = int(n)
        while len(rest) < n:
            rest += self._recv()
        self.buf = rest[n:]
        return json.loads(rest[:n])

    def close(self):
        try:
            self.cmd("WebDriver:DeleteSession")
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def cmd(self, name, params=None):
        self.msgid += 1
        payload = json.dumps([0, self.msgid, name, params or {}]).encode()
        self.sock.sendall(b"%d:%s" % (len(payload), payload))
        msg = self._read()
        if isinstance(msg, list) and len(msg) == 4:
            if msg[2]:
                raise RuntimeError(msg[2].get("message") or json.dumps(msg[2], indent=2))
            return unwrap(msg[3])
        return unwrap(msg)

    def js(self, script, *args):
        return self.cmd("WebDriver:ExecuteScript", {"script": script, "args": list(args)})

    def js_async(self, script, *args):
        return self.cmd(
            "WebDriver:ExecuteAsyncScript",
            {
                "script": (
                    "const __done = arguments[arguments.length - 1];"
                    "const __args = Array.from(arguments).slice(0, -1);"
                    "Promise.resolve((async (...arguments) => {" + script + "})(...__args))"
                    ".then(v => __done({ok: true, value: v}), e => __done({ok: false, error: String(e)}));"
                ),
                "args": list(args),
            },
        )

    def element(self, selector):
        try:
            found = self.cmd("WebDriver:FindElement", {"using": "css selector", "value": selector})
        except RuntimeError:
            return None
        return next(iter(found.values())) if isinstance(found, dict) else found


def unwrap(result):
    if isinstance(result, dict) and set(result) == {"value"}:
        return result["value"]
    return result


def unwrap_async(result):
    if isinstance(result, dict) and "ok" in result:
        if not result["ok"]:
            raise RuntimeError(result.get("error") or "async script failed")
        return result.get("value")
    return result


# --- Process & Profile -----------------------------------------------------

def in_bundle(path):
    if path.rstrip("/").endswith(".app") and os.path.isdir(path):
        return os.path.join(path.rstrip("/"), BUNDLE_EXE)
    return path


def firefox_binary():
    override = os.environ.get("FFDEBUG_FIREFOX")
    if override:
        path = in_bundle(os.path.expanduser(override))
        if not os.path.isfile(path):
            sys.exit(f"FFDEBUG_FIREFOX is not an executable: {path}")
        return path
    for name, bundle in BINARIES:
        path = shutil.which(name)
        if path:
            return path
        if sys.platform != "darwin":
            continue
        for directory in APP_DIRS:
            path = os.path.join(directory, bundle, BUNDLE_EXE)
            if os.path.isfile(path):
                return path
    hint = "/Applications/Firefox.app" if sys.platform == "darwin" else "/path/to/firefox"
    sys.exit(f"no Firefox binary found -- set FFDEBUG_FIREFOX={hint}")


def write_profile(fresh=False, extra_prefs=None):
    if fresh and os.path.isdir(PROFILE):
        shutil.rmtree(PROFILE)
    os.makedirs(PROFILE, exist_ok=True)
    prefs = dict(PREFS)
    if extra_prefs:
        prefs.update(extra_prefs)
    lines = ["// Generated by ffdebug.py -- rewritten on every launch.\n"]
    for name, value in prefs.items():
        lines.append(f"user_pref({json.dumps(name)}, {json.dumps(value)});\n")
    with open(os.path.join(PROFILE, "user.js"), "w") as f:
        f.writelines(lines)


def running_pid():
    try:
        with open(PIDFILE) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def port_open(port=PORT):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((HOST, port)) == 0


def wait_for_port(port=PORT, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(port):
            return True
        time.sleep(0.2)
    return False


# --- Stylesheets & Stylo CSS Validation ------------------------------------

# Load userChrome.css into chrome browser windows only (via windowUtils.loadSheet)
# and install a one-time observer so newly opened windows inherit it automatically.
LOAD_CHROME_SHEET_JS = """
    const [path] = arguments;
    const spec = PathUtils.toFileURI(path);
    const prev = Services.prefs.getStringPref("ffdebug.chromeSheet", "");
    const TYPE = Ci.nsIDOMWindowUtils.USER_SHEET;

    const applyToWindow = win => {
      if (!win.windowUtils) { return; }
      if (prev) {
        try { win.windowUtils.removeSheet(Services.io.newURI(prev), TYPE); } catch {}
      }
      try { win.windowUtils.removeSheet(Services.io.newURI(spec), TYPE); } catch {}
      win.windowUtils.loadSheet(Services.io.newURI(spec), TYPE);
    };

    for (const win of Services.wm.getEnumerator("navigator:browser")) {
      applyToWindow(win);
    }
    Services.prefs.setStringPref("ffdebug.chromeSheet", spec);

    const global = Cu.getGlobalForObject(Services);
    if (!global.__ffdebugObserverInstalled) {
      global.__ffdebugObserverInstalled = true;
      Services.obs.addObserver((subject) => {
        const current = Services.prefs.getStringPref("ffdebug.chromeSheet", "");
        if (!current || !subject?.windowUtils) { return; }
        try { subject.windowUtils.loadSheet(Services.io.newURI(current), TYPE); } catch {}
      }, "browser-delayed-startup-finished");
    }
    return spec;
"""

# Load userContent.css via nsIStyleSheetService so it propagates to all content
# processes (about: pages, pdf.js, web tabs) immediately on every reload.
LOAD_CONTENT_SHEET_JS = """
    const [path] = arguments;
    const sss = Cc["@mozilla.org/content/style-sheet-service;1"]
                  .getService(Ci.nsIStyleSheetService);
    const drop = spec => {
      if (!spec) { return; }
      const uri = Services.io.newURI(spec);
      if (sss.sheetRegistered(uri, sss.USER_SHEET)) {
        sss.unregisterSheet(uri, sss.USER_SHEET);
      }
    };
    const prev = Services.prefs.getStringPref("ffdebug.contentSheet", "");
    drop(prev);
    const spec = PathUtils.toFileURI(path);
    drop(spec);
    sss.loadAndRegisterSheet(Services.io.newURI(spec), sss.USER_SHEET);
    Services.prefs.setStringPref("ffdebug.contentSheet", spec);
    return spec;
"""

# Validate CSS using Firefox's real Stylo parser via InspectorUtils.parseStyleSheet
# in the chrome document (which accepts chrome-only media queries like -moz-pref).
CHECK_CSS_JS = """
    const [text] = arguments;
    window.docShell.cssErrorReportingEnabled = true;
    const before = (Services.console.getMessageArray() || []).length;
    const style = document.createElement("style");
    document.documentElement.appendChild(style);
    try {
      InspectorUtils.parseStyleSheet(style.sheet, text);
    } finally {
      style.remove();
    }
    const msgs = (Services.console.getMessageArray() || []).slice(before);
    const errors = [];
    for (const msg of msgs) {
      try {
        const e = msg.QueryInterface(Ci.nsIScriptError);
        if (e.category === "CSS Parser") {
          errors.push({
            line: e.lineNumber,
            col: e.columnNumber,
            message: e.errorMessage,
          });
        }
      } catch {}
    }
    return errors;
"""


def relpath(path):
    try:
        return os.path.relpath(path, REPO)
    except ValueError:
        return path


def load_sheets(m, chrome_css=CHROME_SHEET, content_css=CONTENT_SHEET, validate=True):
    loaded = []
    problems = 0
    if chrome_css and os.path.isfile(chrome_css):
        path = os.path.abspath(chrome_css)
        m.js(LOAD_CHROME_SHEET_JS, path)
        loaded.append(relpath(path))
        if validate:
            problems += print_css_check(m, path)
    if content_css and os.path.isfile(content_css):
        path = os.path.abspath(content_css)
        m.js(LOAD_CONTENT_SHEET_JS, path)
        loaded.append(relpath(path))
        if validate:
            problems += print_css_check(m, path)
    return loaded, problems


def check_css_file(m, path):
    with open(path) as f:
        text = f.read()
    return m.js(CHECK_CSS_JS, text)


def print_css_check(m, path, stream=sys.stderr):
    errors = check_css_file(m, path)
    for err in errors:
        print(f"  {relpath(path)}:{err['line']}:{err['col']}: {err['message']}", file=stream)
    return len(errors)


def strip_springs(m):
    return m.js("""
        const removed = [];
        for (const id of CustomizableUI.getWidgetIdsInArea("nav-bar") || []) {
          if (id.startsWith("customizableui-special-spring")) {
            CustomizableUI.removeWidgetFromArea(id);
            removed.push(id);
          }
        }
        return removed;
    """)


# --- Lifecycle Commands ----------------------------------------------------

def parse_size(text):
    m = re.fullmatch(r"(\d+)[xX](\d+)", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"expected WxH (e.g. 1280x800), got {text!r}")
    return int(m.group(1)), int(m.group(2))


def parse_bool_flag(text):
    low = text.lower()
    if low in ("1", "true", "on", "yes"):
        return True
    if low in ("0", "false", "off", "no"):
        return False
    raise argparse.ArgumentTypeError(f"expected on/off or true/false, got {text!r}")


def apply_state(m, *, density=None, tight_corners=None, darker_palette=None,
                scheme=None, customizing=None, bookmarks=None, vertical_tabs=None,
                keep_popups=None, size=None):
    if density is not None:
        m.js("Services.prefs.setIntPref('browser.uidensity', arguments[0]);", DENSITIES[density])
    if tight_corners is not None:
        m.js("Services.prefs.setBoolPref('uc.tight-corners', arguments[0]);", tight_corners)
    if darker_palette is not None:
        m.js("Services.prefs.setBoolPref('uc.darker-palette', arguments[0]);", darker_palette)
    if bookmarks is not None:
        m.js("""
            const [show] = arguments;
            const val = show ? "always" : "never";
            Services.prefs.setStringPref("browser.toolbars.bookmarks.visibility", val);
            const bar = document.getElementById("PersonalToolbar");
            if (bar && typeof setToolbarVisibility === "function") {
              setToolbarVisibility(bar, val);
            }
        """, bookmarks)
    if vertical_tabs is not None:
        m.js("Services.prefs.setBoolPref('sidebar.verticalTabs', arguments[0]);", vertical_tabs)
    if keep_popups is not None:
        m.js("Services.prefs.setBoolPref('ui.popup.disable_autohide', arguments[0]);", keep_popups)
    if scheme is not None:
        theme_id = THEMES[scheme]
        unwrap_async(m.js_async("""
            const [themeId] = arguments;
            const { AddonManager } = ChromeUtils.importESModule(
              "resource://gre/modules/AddonManager.sys.mjs"
            );
            const addon = await AddonManager.getAddonByID(themeId);
            if (!addon) { throw new Error("Theme not found: " + themeId); }
            await addon.enable();
        """, theme_id))
    if customizing is not None:
        m.js("""
            const [enter] = arguments;
            if (enter && !document.documentElement.hasAttribute("customizing")) {
              gCustomizeMode.enter();
            } else if (!enter && document.documentElement.hasAttribute("customizing")) {
              gCustomizeMode.exit();
            }
        """, customizing)
    if size is not None:
        m.js("window.resizeTo(arguments[0], arguments[1]);", size[0], size[1])


def get_state(m):
    return m.js("""
        const root = document.documentElement;
        const cs = window.getComputedStyle(root);
        const getBool = (name, fallback = null) => {
          try { return Services.prefs.getBoolPref(name); } catch { return fallback; }
        };
        const getInt = (name, fallback = null) => {
          try { return Services.prefs.getIntPref(name); } catch { return fallback; }
        };
        const personal = document.getElementById("PersonalToolbar");
        return {
          version: Services.appinfo.version,
          density: getInt("browser.uidensity", 0),
          tightCorners: getBool("uc.tight-corners", false),
          darkerPalette: getBool("uc.darker-palette", false),
          bookmarks: personal ? !personal.collapsed : false,
          verticalTabs: getBool("sidebar.verticalTabs", false),
          keepPopups: getBool("ui.popup.disable_autohide", false),
          private: root.getAttribute("privatebrowsingmode") === "temporary",
          themeId: Services.prefs.getStringPref("extensions.activeThemeID", ""),
          dark: InspectorUtils.isUsedColorSchemeDark(root),
          customizing: root.hasAttribute("customizing"),
          stacked: cs.getPropertyValue("--uc-stacked").trim() === "1",
          urlbarOpen: !!window.gURLBar?.view?.isOpen,
          movingTab: !!window.gBrowser?.tabContainer?.hasAttribute("movingtab"),
          width: window.outerWidth,
          height: window.outerHeight,
          windows: Array.from(Services.wm.getEnumerator("navigator:browser")).length,
          tabUrl: window.gBrowser?.selectedBrowser?.currentURI?.spec || "",
          chromeSheet: Services.prefs.getStringPref("ffdebug.chromeSheet", ""),
          contentSheet: Services.prefs.getStringPref("ffdebug.contentSheet", ""),
        };
    """)


def watch_loop(proc, chrome_css, content_css):
    targets = []
    for kind, path in (("chrome", chrome_css), ("content", content_css)):
        if path and os.path.isfile(path):
            abs_path = os.path.abspath(path)
            targets.append((kind, abs_path))
    mtimes = {path: os.stat(path).st_mtime_ns for _, path in targets}

    while proc.poll() is None:
        time.sleep(0.25)
        changed = []
        for kind, path in targets:
            try:
                now = os.stat(path).st_mtime_ns
            except FileNotFoundError:
                continue  # Mid-save for editors that write via rename.
            if now != mtimes[path]:
                mtimes[path] = now
                changed.append((kind, path))
        if not changed:
            continue
        try:
            with Marionette() as m:
                for kind, path in changed:
                    js = LOAD_CHROME_SHEET_JS if kind == "chrome" else LOAD_CONTENT_SHEET_JS
                    m.js(js, path)
                    errs = print_css_check(m, path)
                    suffix = f" ({errs} CSS warning/error)" if errs else ""
                    print(
                        f"{time.strftime('%H:%M:%S')} reloaded {relpath(path)}{suffix}",
                        file=sys.stderr,
                        flush=True,
                    )
        except SystemExit as e:
            print(f"{time.strftime('%H:%M:%S')} reload skipped: {e}", file=sys.stderr, flush=True)


def do_launch(args):
    """Start Firefox on the debug profile with always-on hot reload."""
    if running_pid() or port_open():
        sys.exit("already running -- use './ffdebug.py restart' or './ffdebug.py stop'")

    extra_prefs = {}
    if args.density:
        extra_prefs["browser.uidensity"] = DENSITIES[args.density]
    if args.tight_corners is not None:
        extra_prefs["uc.tight-corners"] = args.tight_corners
    if args.darker_palette is not None:
        extra_prefs["uc.darker-palette"] = args.darker_palette

    write_profile(fresh=args.fresh, extra_prefs=extra_prefs)

    env = dict(os.environ)
    env["MOZ_REMOTE_ALLOW_SYSTEM_ACCESS"] = "1"
    if args.headed:
        env.pop("MOZ_HEADLESS", None)
    else:
        env["MOZ_HEADLESS"] = "1"
    argv = [
        firefox_binary(),
        "--no-remote",
        "--profile", PROFILE,
        "--marionette",
        "--remote-allow-system-access",
    ]
    if args.url:
        argv.append(args.url)

    proc = subprocess.Popen(argv, env=env)
    with open(PIDFILE, "w") as f:
        f.write(str(proc.pid))

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        if not wait_for_port():
            sys.exit(f"Marionette never came up on port {PORT}")

        with Marionette() as m:
            if not args.keep_springs:
                strip_springs(m)
            apply_state(m, scheme=args.scheme, size=args.size)
            loaded, _ = load_sheets(m, args.chrome_css, args.content_css, validate=True)
            if args.toolbox:
                open_toolbox(m)
            info = get_state(m)

        sheets_str = ", ".join(loaded) if loaded else "(none)"
        print(
            f"firefox {info['version']}  pid {proc.pid}  marionette {PORT}  {info['width']}x{info['height']}",
            file=sys.stderr,
        )
        print(f"loaded {sheets_str}", file=sys.stderr)
        if args.no_watch:
            print("running -- ctrl-c or './ffdebug.py stop' to quit", file=sys.stderr, flush=True)
            proc.wait()
        else:
            print("watching sheets -- ctrl-c or './ffdebug.py stop' to quit", file=sys.stderr, flush=True)
            watch_loop(proc, args.chrome_css, args.content_css)
    except KeyboardInterrupt:
        pass
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if os.path.exists(PIDFILE):
            os.remove(PIDFILE)


def do_stop(args):
    pid = running_pid()
    if not pid:
        if os.path.exists(PIDFILE):
            os.remove(PIDFILE)
        print("not running")
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, signal.SIGKILL)
    if os.path.exists(PIDFILE):
        os.remove(PIDFILE)
    print(f"stopped {pid}")


def do_restart(args):
    do_stop(args)
    for _ in range(50):
        if not port_open():
            break
        time.sleep(0.1)
    do_launch(args)


def print_state(info):
    density = DENSITY_NAMES.get(info["density"], str(info["density"]))
    theme = THEME_NAMES.get(info["themeId"], info["themeId"] or "-")
    scheme = "dark" if info["dark"] else "light"
    flags = []
    if info.get("private"):
        flags.append("private")
    if info["tightCorners"]:
        flags.append("uc.tight-corners")
    if info["darkerPalette"]:
        flags.append("uc.darker-palette")
    if info.get("bookmarks"):
        flags.append("bookmarks")
    if info.get("verticalTabs"):
        flags.append("vertical-tabs")
    if info["stacked"]:
        flags.append("stacked")
    if info["customizing"]:
        flags.append("customizing")
    if info.get("keepPopups"):
        flags.append("keep-popups")
    if info.get("urlbarOpen"):
        flags.append("urlbar-open")
    if info.get("movingTab"):
        flags.append("movingtab")
    print(f"firefox     {info['version']}  ({info['windows']} window(s))")
    print(f"window      {info['width']}x{info['height']}  density={density}  theme={theme} ({scheme})")
    print(f"flags       {', '.join(flags) if flags else '-'}")
    print(f"tab         {info['tabUrl'] or '-'}")
    print(f"userChrome  {info['chromeSheet'] or '-'}")
    print(f"userContent {info['contentSheet'] or '-'}")


def do_status(args):
    pid = running_pid()
    up = port_open()
    print(f"pid         {pid or '-'}")
    print(f"marionette  {PORT} {'up' if up else 'down'}")
    print(f"profile     {PROFILE}")
    if not up:
        return
    with Marionette(window=args.window) as m:
        print_state(get_state(m))


def do_reload(args):
    with Marionette() as m:
        loaded, problems = load_sheets(m, args.chrome_css, args.content_css, validate=True)
    print("reloaded " + (", ".join(loaded) if loaded else "(none)"))
    return 1 if problems else 0


def do_check(args):
    files = args.files or [p for p in (CHROME_SHEET, CONTENT_SHEET) if os.path.isfile(p)]
    if not files:
        sys.exit("no stylesheets found to check")
    total = 0
    with Marionette() as m:
        for f in files:
            path = os.path.abspath(f)
            if not os.path.isfile(path):
                sys.exit(f"no such stylesheet: {path}")
            errs = check_css_file(m, path)
            for err in errs:
                print(f"{relpath(path)}:{err['line']}:{err['col']}: {err['message']}")
            total += len(errs)
            status = "ok" if not errs else f"{len(errs)} issue(s)"
            print(f"{relpath(path)}: {status}")
    return 1 if total else 0


# --- Theme State & UI Control ----------------------------------------------

def do_state(args):
    with Marionette(window=args.window) as m:
        apply_state(
            m,
            density=args.density,
            tight_corners=args.tight_corners,
            darker_palette=args.darker_palette,
            scheme=args.scheme,
            customizing=args.customizing,
            bookmarks=args.bookmarks,
            vertical_tabs=args.vertical_tabs,
            keep_popups=args.keep_popups,
            size=args.size,
        )
        info = get_state(m)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print_state(info)


# Keep popups open while debugging from another window/terminal, and remember
# whether we turned disable_autohide on so `ui close` can restore it.
ENABLE_KEEP_POPUPS_JS = """
    const cur = Services.prefs.getBoolPref("ui.popup.disable_autohide", false);
    if (!cur) {
      Services.prefs.setBoolPref("ui.popup.disable_autohide", true);
      Services.prefs.setBoolPref("ffdebug.autohideOverridden", true);
    }
"""

MENU_TARGETS = {
    "tab": ("tabContextMenu", None),
    "toolbar": ("toolbar-context-menu", "#nav-bar"),
}


def do_ui(args):
    action = args.action
    with Marionette(window=args.window) as m:
        if action == "urlbar":
            query = args.target if args.target is not None else "about"
            res = unwrap_async(m.js_async(ENABLE_KEEP_POPUPS_JS + """
                const [query] = arguments;
                window.focus();
                gURLBar.focus();
                gURLBar.value = query;
                gURLBar.startQuery({searchString: query, allowAutofill: false});
                for (let i = 0; i < 30; i++) {
                  if (gURLBar.view.isOpen && gURLBar.panel.querySelectorAll(".urlbarView-row").length) {
                    break;
                  }
                  await new Promise(r => setTimeout(r, 50));
                }
                const r = gURLBar.panel.getBoundingClientRect();
                return {
                  open: gURLBar.view.isOpen,
                  rows: gURLBar.panel.querySelectorAll(".urlbarView-row").length,
                  width: Math.round(r.width),
                  height: Math.round(r.height),
                };
            """, query))
            print(f"urlbar {'open' if res['open'] else 'closed'} ({res['rows']} rows, {res['width']}x{res['height']})")
        elif action == "appmenu":
            unwrap_async(m.js_async(ENABLE_KEEP_POPUPS_JS + """
                await PanelUI.show();
            """))
            print("appmenu open (disable_autohide on; run 'ui close' to dismiss)")
        elif action == "menu":
            which = args.target or "tab"
            popup_id, anchor_sel = MENU_TARGETS.get(which, (which.lstrip("#"), None))
            res = unwrap_async(m.js_async(ENABLE_KEEP_POPUPS_JS + """
                const [popupId, anchorSel] = arguments;
                const popup = document.getElementById(popupId);
                if (!popup) { throw new Error("No popup with id: " + popupId); }
                const anchor = anchorSel ? document.querySelector(anchorSel) : gBrowser.selectedTab;
                popup.openPopup(anchor, "after_start", 0, 0, popup.localName === "menupopup", false);
                for (let i = 0; i < 20; i++) {
                  if (popup.state === "open") { break; }
                  await new Promise(r => setTimeout(r, 30));
                }
                const r = popup.getBoundingClientRect();
                return {state: popup.state, width: Math.round(r.width), height: Math.round(r.height)};
            """, popup_id, anchor_sel))
            print(f"#{popup_id} {res['state']} ({res['width']}x{res['height']}; run 'ui close' to dismiss)")
        elif action == "drag":
            src_idx = int(args.target) if args.target is not None else 0
            dst_idx = int(args.extra) if args.extra is not None else (1 if src_idx == 0 else 0)
            res = m.js("""
                const [srcIdx, dstIdx] = arguments;
                const tabs = gBrowser.tabs;
                if (tabs.length < 2) {
                  throw new Error("Need at least 2 tabs to drag -- run './ffdebug.py open about:blank' first");
                }
                const src = tabs[srcIdx];
                const dst = tabs[dstIdx];
                if (!src || !dst) {
                  throw new Error(`Invalid tab index (${srcIdx} -> ${dstIdx}, have ${tabs.length} tabs)`);
                }
                const r0 = src.getBoundingClientRect();
                const r1 = dst.getBoundingClientRect();
                const dt = new DataTransfer("dragstart", false);
                src.dispatchEvent(new DragEvent("dragstart", {
                  bubbles: true, cancelable: true, view: window,
                  clientX: r0.x + r0.width / 2, clientY: r0.y + r0.height / 2,
                  screenX: window.mozInnerScreenX + r0.x + r0.width / 2,
                  screenY: window.mozInnerScreenY + r0.y + r0.height / 2,
                  dataTransfer: dt,
                }));
                dst.dispatchEvent(new DragEvent("dragover", {
                  bubbles: true, cancelable: true, view: window,
                  clientX: r1.x + r1.width / 2, clientY: r1.y + r1.height / 2,
                  screenX: window.mozInnerScreenX + r1.x + r1.width / 2,
                  screenY: window.mozInnerScreenY + r1.y + r1.height / 2,
                  dataTransfer: dt,
                }));
                window.__ffdebugDrag = {tab: src, dt};
                return {
                  movingtab: gBrowser.tabContainer.hasAttribute("movingtab"),
                  toolboxMoving: gNavToolbox.hasAttribute("movingtab"),
                  srcIdx, dstIdx,
                };
            """, src_idx, dst_idx)
            print(f"dragging tab {res['srcIdx']} -> {res['dstIdx']} (movingtab={res['movingtab']}; run 'ui close' to end)")
        elif action == "customize":
            entered = m.js("""
                if (document.documentElement.hasAttribute("customizing")) {
                  gCustomizeMode.exit();
                  return false;
                }
                gCustomizeMode.enter();
                return true;
            """)
            print("customize mode entered" if entered else "customize mode exited")
        elif action == "close":
            m.js("""
                if (window.__ffdebugDrag) {
                  try {
                    const {tab, dt} = window.__ffdebugDrag;
                    tab.dispatchEvent(new DragEvent("dragend", {
                      bubbles: true, cancelable: true, view: window, dataTransfer: dt,
                    }));
                  } catch {}
                  delete window.__ffdebugDrag;
                }
                try { PanelUI.hide(); } catch {}
                try { gURLBar.view.close(); gURLBar.blur(); } catch {}
                if (document.documentElement.hasAttribute("customizing")) {
                  gCustomizeMode.exit();
                }
                for (const p of document.querySelectorAll("panel, menupopup")) {
                  if (p.state === "open" || p.state === "showing") {
                    try { p.hidePopup(); } catch {}
                  }
                }
                if (Services.prefs.getBoolPref("ffdebug.autohideOverridden", false)) {
                  Services.prefs.clearUserPref("ui.popup.disable_autohide");
                  Services.prefs.clearUserPref("ffdebug.autohideOverridden");
                }
            """)
            print("closed popups and active UI states")
        elif action in ("hover", "focus", "active"):
            if not args.target:
                sys.exit(f"'ui {action}' requires a selector")
            pseudo = f":{action}"
            ok = m.js("""
                const [sel, pseudo] = arguments;
                const el = document.querySelector(sel);
                if (!el) { return false; }
                InspectorUtils.addPseudoClassLock(el, pseudo);
                return true;
            """, args.target, pseudo)
            if not ok:
                sys.exit(f"no element matches {args.target}")
            print(f"locked {pseudo} on {args.target}")
        elif action == "unlock":
            count = m.js("""
                const [sel] = arguments;
                if (sel) {
                  const el = document.querySelector(sel);
                  if (!el) { return 0; }
                  InspectorUtils.clearPseudoClassLocks(el);
                  return 1;
                }
                let n = 0;
                for (const el of document.querySelectorAll("*")) {
                  for (const p of [":hover", ":focus", ":active", ":focus-visible", ":focus-within"]) {
                    if (InspectorUtils.hasPseudoClassLock(el, p)) {
                      InspectorUtils.clearPseudoClassLocks(el);
                      n++;
                      break;
                    }
                  }
                }
                return n;
            """, args.target)
            print(f"cleared pseudo-class locks on {count} element(s)")


def open_toolbox(m):
    m.js("""
        const { BrowserToolboxLauncher } = ChromeUtils.importESModule(
          "resource://devtools/client/framework/browser-toolbox/Launcher.sys.mjs"
        );
        BrowserToolboxLauncher.init();
    """)


def do_toolbox(args):
    with Marionette() as m:
        open_toolbox(m)
    print("Browser Toolbox launched")


# --- Inspection & Capture --------------------------------------------------

INSPECT_JS = """
    const [selectors, props] = arguments;
    return selectors.map(sel => {
      const el = document.querySelector(sel);
      if (!el) { return {selector: sel, found: false}; }
      const r = el.getBoundingClientRect();
      const cs = window.getComputedStyle(el);
      const style = {};
      for (const p of props) { style[p] = cs.getPropertyValue(p); }
      const attrs = {};
      for (const a of el.attributes) {
        if (["id", "class", "style"].includes(a.name)) { continue; }
        attrs[a.name] = a.value;
      }
      return {
        selector: sel,
        found: true,
        tag: el.localName,
        id: el.id || null,
        classes: Array.from(el.classList),
        attrs,
        rect: {
          x: Math.round(r.x), y: Math.round(r.y),
          width: Math.round(r.width), height: Math.round(r.height),
        },
        hidden: r.width === 0 && r.height === 0,
        style,
      };
    });
"""

DEFAULT_PROPS = (
    "display", "position", "order", "flex",
    "width", "height", "margin", "padding", "border-radius",
)


def do_inspect(args):
    props = args.props.split(",") if args.props else list(DEFAULT_PROPS)
    ctx = "content" if args.tab else "chrome"
    with Marionette(context=ctx, window=args.window) as m:
        results = m.js(INSPECT_JS, args.selectors, props)
    if args.json:
        print(json.dumps(results, indent=2))
        return
    for r in results:
        if not r["found"]:
            print(f"{r['selector']}: not found")
            continue
        rect = r["rect"]
        flag = "  (zero-size)" if r["hidden"] else ""
        classes = "".join(f".{c}" for c in r["classes"])
        ident = f"<{r['tag']}{'#' + r['id'] if r['id'] else ''}{classes}>"
        print(f"{r['selector']}  {ident}{flag}")
        print(f"  rect          x={rect['x']} y={rect['y']} w={rect['width']} h={rect['height']}")
        if r["attrs"]:
            interesting = " ".join(
                f"{k}={v!r}" if v else k for k, v in list(r["attrs"].items())[:8]
            )
            print(f"  attrs         {interesting}")
        for name, value in r["style"].items():
            if value:
                print(f"  {name:<13} {value}")


RULES_JS = """
    const [selector, pseudo, propFilter, inTab] = arguments;
    let doc = document;
    if (inTab) {
      doc = gBrowser.selectedBrowser.contentDocument;
      if (!doc) {
        throw new Error("Active tab is in a remote content process; use inspect/eval --tab");
      }
    }
    const el = doc.querySelector(selector);
    if (!el) { return null; }

    const selectorOf = rule => {
      let cur = rule;
      while (cur) {
        if (cur.selectorText) { return cur.selectorText; }
        cur = cur.parentRule;
      }
      return "(nested)";
    };

    const parseDecls = style => {
      // cssText preserves shorthands with var(...) instead of empty pending-substitution longhands.
      const out = [];
      const text = style.cssText || "";
      let depth = 0, start = 0;
      const parts = [];
      for (let i = 0; i < text.length; i++) {
        const c = text[i];
        if (c === "(") { depth++; }
        else if (c === ")") { depth = Math.max(0, depth - 1); }
        else if (c === ";" && depth === 0) {
          parts.push(text.slice(start, i));
          start = i + 1;
        }
      }
      if (start < text.length) { parts.push(text.slice(start)); }
      for (const raw of parts) {
        const colon = raw.indexOf(":");
        if (colon < 0) { continue; }
        const name = raw.slice(0, colon).trim();
        const val = raw.slice(colon + 1).trim();
        if (!name || !val) { continue; }
        if (propFilter && !name.includes(propFilter)) { continue; }
        out.push([name, val]);
      }
      return out;
    };

    const out = [];
    for (const rule of InspectorUtils.getMatchingCSSRules(el, pseudo || "")) {
      if (!rule.style) { continue; }
      const decls = parseDecls(rule.style);
      if (propFilter && !decls.length) { continue; }
      out.push({
        href: rule.parentStyleSheet?.href || "(inline)",
        line: InspectorUtils.getRelativeRuleLine(rule),
        selector: selectorOf(rule),
        decls,
      });
    }
    return out;
"""


def do_rules(args):
    with Marionette(window=args.window) as m:
        results = m.js(RULES_JS, args.selector, args.pseudo, args.prop, args.tab)
    if results is None:
        sys.exit(f"no element matches {args.selector}")
    if args.json:
        print(json.dumps(results, indent=2))
        return
    if not results:
        print("no matching rules")
        return
    for r in results:
        href = r["href"]
        if href.startswith("file://"):
            href = os.path.basename(href)
        print(f"{r['selector']}  [{href}:{r['line']}]")
        for name, val in r["decls"]:
            print(f"  {name}: {val};")


VARS_JS = """
    const [selector, pattern] = arguments;
    const el = document.querySelector(selector);
    if (!el) { return null; }
    const cs = window.getComputedStyle(el);
    const re = pattern ? new RegExp(pattern, "i") : null;
    const found = {};
    for (let i = 0; i < cs.length; i++) {
      const name = cs[i];
      if (!name.startsWith("--")) { continue; }
      if (re && !re.test(name)) { continue; }
      found[name] = cs.getPropertyValue(name).trim();
    }
    return found;
"""


def do_vars(args):
    ctx = "content" if args.tab else "chrome"
    with Marionette(context=ctx, window=args.window) as m:
        result = m.js(VARS_JS, args.selector, args.pattern)
    if result is None:
        sys.exit(f"no element matches {args.selector}")
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    if not result:
        print("no matching CSS variables")
        return
    width = max(len(k) for k in result)
    for name in sorted(result):
        print(f"{name:<{width}}  {result[name]}")


def do_shot(args):
    ctx = "content" if args.tab else "chrome"
    with Marionette(context=ctx, window=args.window) as m:
        params = {"full": True, "hash": False}
        if args.selector:
            if not args.tab:
                tag = m.js("""
                    const el = document.querySelector(arguments[0]);
                    return el ? (el.closest("panel, menupopup")?.localName || null) : null;
                """, args.selector)
                if tag:
                    print(
                        f"warning: {args.selector} is inside a native XUL <{tag}> widget; "
                        "Marionette screenshots only capture the main window and HTML popovers (like .urlbarView)",
                        file=sys.stderr,
                    )
            ref = m.element(args.selector)
            if not ref:
                sys.exit(f"no element matches {args.selector}")
            params = {"id": ref, "full": False, "hash": False}
        data = m.cmd("WebDriver:TakeScreenshot", params)
    with open(args.out, "wb") as f:
        f.write(base64.b64decode(data))
    print(args.out)


def do_eval(args):
    script = sys.stdin.read() if args.script == "-" else args.script
    ctx = "content" if args.tab else "chrome"
    with Marionette(context=ctx, window=args.window) as m:
        try:
            result = m.js("return (\n" + script + "\n);")
        except RuntimeError as e:
            if "SyntaxError" not in str(e):
                raise
            result = m.js(script)
    print(json.dumps(result, indent=2))


ERRORS_JS = """
    const [clear, cssOnly] = arguments;
    const out = [];
    for (const msg of Services.console.getMessageArray() || []) {
      try {
        const e = msg.QueryInterface(Ci.nsIScriptError);
        if (cssOnly && e.category !== "CSS Parser") { continue; }
        out.push({
          kind: e.isWarning ? "warning" : "error",
          category: e.category,
          message: e.errorMessage,
          source: e.sourceName,
          line: e.lineNumber,
        });
      } catch {
        if (!cssOnly) {
          out.push({kind: "log", message: String(msg.message ?? msg)});
        }
      }
    }
    if (!cssOnly) {
      const storage = Cc["@mozilla.org/consoleAPI-storage;1"]
                        .getService(Ci.nsIConsoleAPIStorage);
      for (const e of storage.getEvents(null) || []) {
        if (e.level !== "error" && e.level !== "warn") { continue; }
        out.push({
          kind: e.level === "warn" ? "warning" : "error",
          category: "console",
          message: (e.arguments || []).map(String).join(" "),
          source: e.filename,
          line: e.lineNumber,
        });
      }
      if (clear) { storage.clearEvents(); }
    }
    if (clear) { Services.console.reset(); }
    return out;
"""


def do_errors(args):
    with Marionette() as m:
        entries = m.js(ERRORS_JS, args.clear, args.css)
    if not entries:
        print("no errors")
        return
    for e in entries:
        where = e.get("source") or ""
        if where and e.get("line"):
            where += f":{e['line']}"
        head = " ".join(p for p in (e.get("category"), where) if p)
        print(f"[{e['kind']}] {head}\n  {e['message']}")


def do_toolbar(args):
    with Marionette() as m:
        if args.reset:
            m.js("CustomizableUI.reset();")
        if args.strip_springs:
            strip_springs(m)
        areas = m.js("""
            const areas = {};
            for (const area of CustomizableUI.areas) {
              try { areas[area] = CustomizableUI.getWidgetIdsInArea(area); } catch { areas[area] = null; }
            }
            return areas;
        """)
    if args.json:
        print(json.dumps(areas, indent=2))
        return
    for area, widgets in areas.items():
        print(area)
        for w in widgets or []:
            print(f"  {w}")


def do_pref(args):
    with Marionette() as m:
        if args.list:
            prefs = m.js("""
                const [prefix] = arguments;
                const out = {};
                for (const name of Services.prefs.getChildList(prefix)) {
                  switch (Services.prefs.getPrefType(name)) {
                    case Services.prefs.PREF_BOOL:   out[name] = Services.prefs.getBoolPref(name); break;
                    case Services.prefs.PREF_INT:    out[name] = Services.prefs.getIntPref(name); break;
                    case Services.prefs.PREF_STRING: out[name] = Services.prefs.getStringPref(name); break;
                  }
                }
                return out;
            """, args.name)
            for k in sorted(prefs):
                print(f"{k} = {json.dumps(prefs[k])}")
            return
        if args.reset:
            m.js("Services.prefs.clearUserPref(arguments[0]);", args.name)
            print(f"reset {args.name}")
            return
        if args.value is None:
            value = m.js("""
                const [name] = arguments;
                switch (Services.prefs.getPrefType(name)) {
                  case Services.prefs.PREF_BOOL:   return Services.prefs.getBoolPref(name);
                  case Services.prefs.PREF_INT:    return Services.prefs.getIntPref(name);
                  case Services.prefs.PREF_STRING: return Services.prefs.getStringPref(name);
                  default: return null;
                }
            """, args.name)
            print(json.dumps(value))
            return
        try:
            parsed = json.loads(args.value)
        except json.JSONDecodeError:
            parsed = args.value
        m.js("""
            const [name, value] = arguments;
            if (typeof value === "boolean") { Services.prefs.setBoolPref(name, value); }
            else if (Number.isInteger(value)) { Services.prefs.setIntPref(name, value); }
            else { Services.prefs.setStringPref(name, String(value)); }
        """, args.name, parsed)
        print(f"{args.name} = {json.dumps(parsed)}")


def do_open(args):
    with Marionette() as m:
        m.js("""
            const [url] = arguments;
            const win = Services.wm.getMostRecentWindow("navigator:browser");
            win.openTrustedLinkIn(url, "tab", {inBackground: false});
        """, args.url)
    print(args.url)


def do_window(args):
    with Marionette() as m:
        m.js("""
            const [priv] = arguments;
            Services.wm.getMostRecentWindow("navigator:browser")
                    .OpenBrowserWindow({private: priv});
        """, args.private)
    print("private window" if args.private else "window")


def do_resize(args):
    with Marionette(window=args.window) as m:
        m.js("window.resizeTo(arguments[0], arguments[1]);", args.width, args.height)
        size = m.js("return {width: window.outerWidth, height: window.outerHeight};")
    print(f"{size['width']}x{size['height']}")


# --- CLI -------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "-w", "--window",
        help="target browser window (index, 'private', or 'last')",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def add_launch_args(sp):
        sp.add_argument("--fresh", action="store_true", help="wipe debugprofile first")
        sp.add_argument("--headed", action="store_true", help="run with a visible window")
        sp.add_argument("--url", help="page to open on startup")
        sp.add_argument("--size", type=parse_size, help="initial window size, e.g. 1280x800")
        sp.add_argument("--density", choices=tuple(DENSITIES), help="initial toolbar density")
        sp.add_argument("--tight-corners", type=parse_bool_flag, help="set uc.tight-corners (on/off)")
        sp.add_argument("--darker-palette", type=parse_bool_flag, help="set uc.darker-palette (on/off)")
        sp.add_argument("--scheme", choices=tuple(THEMES), help="Firefox theme (system/light/dark)")
        sp.add_argument("--toolbox", action="store_true", help="open Browser Toolbox on startup")
        sp.add_argument("--keep-springs", action="store_true", help="keep nav-bar flexible springs")
        sp.add_argument("--no-watch", action="store_true", help="do not auto-reload sheets on save")
        sp.add_argument("--chrome-css", default=CHROME_SHEET, help="path to userChrome.css")
        sp.add_argument("--content-css", default=CONTENT_SHEET, help="path to userContent.css")

    sp = sub.add_parser("launch", help="start Firefox, load sheets, and auto-reload on save")
    add_launch_args(sp)
    sp.set_defaults(func=do_launch)

    sp = sub.add_parser("restart", help="stop, then launch again")
    add_launch_args(sp)
    sp.set_defaults(func=do_restart)

    sub.add_parser("stop", help="quit the debug browser").set_defaults(func=do_stop)
    sub.add_parser("status", help="show running instance and theme state").set_defaults(func=do_status)

    sp = sub.add_parser("reload", help="manually reload userChrome.css and userContent.css")
    sp.add_argument("--chrome-css", default=CHROME_SHEET)
    sp.add_argument("--content-css", default=CONTENT_SHEET)
    sp.set_defaults(func=do_reload)

    sp = sub.add_parser("check", help="validate stylesheets with Firefox's CSS parser")
    sp.add_argument("files", nargs="*", help="stylesheets to check (default: chrome/user*.css)")
    sp.set_defaults(func=do_check)

    sp = sub.add_parser("state", help="show or change theme debugging state")
    sp.add_argument("--density", choices=tuple(DENSITIES))
    sp.add_argument("--tight-corners", type=parse_bool_flag)
    sp.add_argument("--darker-palette", type=parse_bool_flag)
    sp.add_argument("--scheme", choices=tuple(THEMES))
    sp.add_argument("--customizing", type=parse_bool_flag)
    sp.add_argument("--bookmarks", type=parse_bool_flag, help="show/hide bookmarks toolbar")
    sp.add_argument("--vertical-tabs", type=parse_bool_flag, help="toggle sidebar.verticalTabs")
    sp.add_argument("--keep-popups", type=parse_bool_flag, help="toggle ui.popup.disable_autohide")
    sp.add_argument("--size", type=parse_size, help="resize window, e.g. 850x700")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=do_state)

    sp = sub.add_parser("ui", help="trigger chrome UI states or lock pseudo-classes")
    sp.add_argument(
        "action",
        choices=("urlbar", "appmenu", "menu", "drag", "customize", "close", "hover", "focus", "active", "unlock"),
    )
    sp.add_argument("target", nargs="?", help="query (urlbar), menu name/id (menu), tab index (drag), or selector")
    sp.add_argument("extra", nargs="?", help="destination tab index for 'ui drag'")
    sp.set_defaults(func=do_ui)

    sub.add_parser("toolbox", help="open Firefox's Browser Toolbox").set_defaults(func=do_toolbox)

    sp = sub.add_parser("inspect", help="rects, attributes, and computed styles for selectors")
    sp.add_argument("selectors", nargs="+")
    sp.add_argument("--props", help="comma-separated property list")
    sp.add_argument("--tab", action="store_true", help="inspect active content tab")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=do_inspect)

    sp = sub.add_parser("rules", help="show matching CSS rules in cascade order")
    sp.add_argument("selector")
    sp.add_argument("--prop", help="only show rules/declarations containing this substring")
    sp.add_argument("--pseudo", help="pseudo-element, e.g. ::before")
    sp.add_argument("--tab", action="store_true", help="inspect active parent-process tab (e.g. about:*)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=do_rules)

    sp = sub.add_parser("vars", help="list computed CSS custom properties")
    sp.add_argument("selector", nargs="?", default=":root")
    sp.add_argument("pattern", nargs="?", help="regex filter on variable name")
    sp.add_argument("--tab", action="store_true", help="inspect active content tab")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=do_vars)

    sp = sub.add_parser("shot", help="screenshot chrome window, element, or active tab")
    sp.add_argument("out")
    sp.add_argument("--selector", help="crop to the first matching element")
    sp.add_argument("--tab", action="store_true", help="capture active content tab")
    sp.set_defaults(func=do_shot)

    sp = sub.add_parser("eval", help="run privileged JS ('-' reads stdin)")
    sp.add_argument("script")
    sp.add_argument("--tab", action="store_true", help="evaluate in active content tab")
    sp.set_defaults(func=do_eval)

    sp = sub.add_parser("errors", help="drain the browser error console")
    sp.add_argument("--css", action="store_true", help="only CSS Parser messages")
    sp.add_argument("--clear", action="store_true")
    sp.set_defaults(func=do_errors)

    sp = sub.add_parser("toolbar", help="show or modify widget placement per toolbar area")
    sp.add_argument("--strip-springs", action="store_true", help="remove nav-bar flexible springs")
    sp.add_argument("--reset", action="store_true", help="reset toolbar layout to Firefox defaults")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=do_toolbar)

    sp = sub.add_parser("pref", help="read, write, reset, or list prefs")
    sp.add_argument("name", help="pref name (or prefix with --list)")
    sp.add_argument("value", nargs="?")
    sp.add_argument("--reset", action="store_true", help="clear user pref")
    sp.add_argument("--list", action="store_true", help="list all prefs matching prefix")
    sp.set_defaults(func=do_pref)

    sp = sub.add_parser("open", help="open a URL in a new tab")
    sp.add_argument("url")
    sp.set_defaults(func=do_open)

    sp = sub.add_parser("window", help="open another browser window")
    sp.add_argument("--private", action="store_true")
    sp.set_defaults(func=do_window)

    sp = sub.add_parser("resize", help="resize the chrome window")
    sp.add_argument("width", type=int)
    sp.add_argument("height", type=int)
    sp.set_defaults(func=do_resize)

    args = p.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
