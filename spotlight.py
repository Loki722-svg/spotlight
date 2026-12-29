"""Spotlight for Windows, frosted glass. Alt+Space to open. Needs PySide6 and watchdog."""
import ast, ctypes, difflib, json, operator, os, re, subprocess, sys, threading, time, webbrowser
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from PySide6.QtCore import (QFileInfo, QRect, Qt, QSize, QTimer, Signal, QEvent, QEasingCurve,
                            QPropertyAnimation, QVariantAnimation)
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QLinearGradient, QFont, QCursor, QIcon
from PySide6.QtWidgets import QApplication, QWidget, QLineEdit, QListWidget, QPushButton, QStyledItemDelegate, QStyle, QFileIconProvider, QSystemTrayIcon, QMenu
from urllib.parse import quote_plus

WIDTH, RADIUS = 760, 30
BAR, PILL, TOP, INK = 64, 464, 74, "#33261f"
TINT = 150  # 0 to 255: lower is clearer glass, higher is whiter
HOME = Path.home()
USAGE_FILE = HOME / ".spotlight_usage.json"
try:
    usage = json.loads(USAGE_FILE.read_text())
except (OSError, ValueError):
    usage = {}
APP_DIRS = [Path(os.getenv(v, "")) / "Microsoft/Windows/Start Menu/Programs"
            for v in ("APPDATA", "PROGRAMDATA") if os.getenv(v)]
SYSTEM = {"windows", "program files", "program files (x86)", "programdata", "users",
          "$recycle.bin", "system volume information", "recovery", "$winreagent"}
FILE_DIRS = [HOME] + [Path(f"{c}:/") for c in "DEFGH" if os.path.exists(f"{c}:/")]
if os.path.exists("C:/"):
    FILE_DIRS += [e.path for e in os.scandir("C:/") if e.is_dir() and e.name.lower() not in SYSTEM]
SKIP = {"$RECYCLE.BIN", "System Volume Information", "Program Files", "Program Files (x86)", "node_modules", "__pycache__", "venv", "AppData"}
index = []  # (lowercase name, display name, path, kind)
scan_lock = threading.Lock()
last_scan = 0.0
busy_until = 0.0  # set while scrolling


def wait_if_scrolling():
    while time.monotonic() < busy_until:
        time.sleep(0.05)


store_apps = []


def load_store_apps():
    """Ask Windows for every app in the Start menu, including Store apps."""
    global store_apps, index
    command = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
               "Get-StartApps | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                             capture_output=True, timeout=30, creationflags=0x08000000)
        data = json.loads(out.stdout.decode("utf-8-sig"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    have = {p.stem.lower() for d in APP_DIRS for p in d.rglob("*.lnk")}
    store_apps = [(a["Name"].lower(), a["Name"], "shell:AppsFolder\\" + a["AppID"], "App")
                  for a in (data if isinstance(data, list) else [data])
                  if a["Name"].lower() not in have and "uninstall" not in a["Name"].lower()]
    with scan_lock:
        index = index + [a for a in store_apps if a not in index]


def hidden(path):
    return any(x in SKIP or x.startswith(".") for x in re.split(r"[\\/]", path))


def apply_changes(changes):
    """changes maps a path to True (now exists) or False (gone)."""
    global index
    with scan_lock:
        folders = {i[2] for i in index if i[3] == "Folder" and i[2] in changes}
        gone = tuple(p + os.sep for p in folders if not changes[p])
        kept = [i for i in index if i[2] not in changes and not (gone and i[2].startswith(gone))]
        for path, there in changes.items():
            if there and os.path.exists(path):
                name = os.path.basename(path)
                kept.append((name.lower(), name, path, "Folder" if os.path.isdir(path) else "File"))
        index = kept


def watchable(path):
    """True if Windows lets us open the folder for change notifications."""
    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(path), 1, 7, None, 3, 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        return False
    kernel.CloseHandle(wintypes.HANDLE(handle))
    return True


def watch_files():
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
    except ImportError:
        print("Install watchdog to see new files instantly")
        return
    pending, lock = {}, threading.Lock()

    class Changes(FileSystemEventHandler):
        def on_any_event(self, e):
            if e.event_type not in ("created", "deleted", "moved"):
                return
            with lock:
                if e.src_path.lower().endswith((".tmp", ".log", ".etl")) and e.event_type != "moved":
                    return
                if not hidden(e.src_path):
                    pending[e.src_path] = e.event_type == "created"
                if e.event_type == "moved" and not hidden(e.dest_path):
                    pending[e.dest_path] = True

    observer = Observer()
    observer.start()
    for d in FILE_DIRS:
        if os.path.isdir(d) and watchable(d):
            try:
                observer.schedule(Changes(), str(d), recursive=True)
            except Exception as e:  # skip this folder, keep watching the rest
                print("Not watching", d, "-", e)
    while True:
        time.sleep(3)
        wait_if_scrolling()
        with lock:
            changes = dict(pending)
            pending.clear()
        if changes:
            apply_changes(changes)


def startup_command():
    if getattr(sys, "frozen", False):  # running as the .exe
        return [sys.executable]
    return [sys.executable.replace("python.exe", "pythonw.exe"), os.path.abspath(__file__)]


def autostart(enable=None):
    """Read, or with enable set, change the 'start with Windows' entry."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                        0, winreg.KEY_ALL_ACCESS) as key:
        if enable is True:
            winreg.SetValueEx(key, "Spotlight", 0, winreg.REG_SZ,
                              subprocess.list2cmdline(startup_command()))
        elif enable is False:
            winreg.DeleteValue(key, "Spotlight")
        try:
            winreg.QueryValueEx(key, "Spotlight")
            return True
        except FileNotFoundError:
            return False


def restart():
    subprocess.Popen(startup_command() + ["--wait"],
                     env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
    QApplication.quit()


def make_tray(bar):
    art = QPixmap(64, 64)
    art.fill(Qt.transparent)
    p = QPainter(art)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#f4e3d3"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(0, 0, 64, 64)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(INK), 6, Qt.SolidLine, Qt.RoundCap))
    p.drawEllipse(16, 16, 24, 24)
    p.drawLine(38, 38, 48, 48)
    p.end()
    tray, menu = QSystemTrayIcon(QIcon(art), bar), QMenu()
    menu.addAction("Open  (Alt+Space)", bar.open_bar)
    auto = menu.addAction("Start with Windows")
    auto.setCheckable(True)
    auto.setChecked(autostart())
    auto.toggled.connect(lambda on: autostart(on))
    menu.addAction("Restart", restart)
    menu.addAction("Quit", QApplication.quit)
    tray.setContextMenu(menu)
    tray.setToolTip("Spotlight")
    tray.activated.connect(lambda why: why == QSystemTrayIcon.Trigger and bar.open_bar())
    tray.menu_ref = menu  # keep the menu alive
    tray.show()
    return tray


def build_index():
    global index, last_scan
    if last_scan and time.monotonic() - last_scan < 600:
        return
    if not scan_lock.acquire(blocking=False):  # a scan is already running
        return
    found = []
    if not index:
        index = found  # first scan: results are searchable while it runs
    for d in APP_DIRS:
        for p in d.rglob("*"):
            if p.suffix.lower() in (".lnk", ".url") and "uninstall" not in p.stem.lower():
                found.append((p.stem.lower(), p.stem, str(p), "App"))
    for d in FILE_DIRS:
        for n, (root, dirs, files) in enumerate(os.walk(d)):
            if n % 20 == 0:
                wait_if_scrolling()
                time.sleep(0.002)
            dirs[:] = [x for x in dirs if x not in SKIP and not x.startswith(".")]
            for name, kind in [(x, "Folder") for x in dirs] + [(x, "File") for x in files]:
                found.append((name.lower(), name, os.path.join(root, name), kind))
            if len(found) > 1_000_000:  # safety cap
                break
    index = found + store_apps
    last_scan = time.monotonic()
    scan_lock.release()


OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: operator.pow,
       ast.USub: operator.neg}


def calc(text):
    def ev(n):
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return n.value
        if isinstance(n, ast.UnaryOp):
            return OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.BinOp):
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and (abs(a) > 1e6 or abs(b) > 100):
                raise ValueError("too large")
            return OPS[type(n.op)](a, b)
        raise ValueError("not math")
    if not any(c in text for c in "+-*/%^"):
        return None
    try:
        return f"{ev(ast.parse(text.replace('^', '**'), mode='eval').body):.12g}"
    except Exception:
        return None


def match(q, name, kind):
    """Lower score is better, None means no match."""
    pos = name.find(q)
    if pos >= 0:
        return 0 if pos == 0 else 1
    plain = re.sub(r"[\W_]+", "", q)
    if plain and plain in re.sub(r"[\W_]+", "", name):  # d.s.a, D_S_A
        return 1
    words = re.split(r"[ _.()-]+", name)
    if "".join(w[:1] for w in words).startswith(q):  # vsc -> Visual Studio Code
        return 1
    letters = iter(name)
    if len(q) > 1 and all(c in letters for c in q):
        return 2
    if kind == "App" and len(q) > 3:  # small typos
        for w in words + [name]:
            if difflib.SequenceMatcher(None, q, w).ratio() >= 0.75:
                return 3
    return None


def modified(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


LIBRARY = {"site-packages", "dist-packages", "zoneinfo", "tzdata", "timezonesets", "lib",
           "libs", "include", "share", "vendor", "anaconda3", "miniconda3"}


def buried(path, kind):
    return kind != "App" and not LIBRARY.isdisjoint(re.split(r"[\\/]", path.lower())[:-1])


def search(q, kinds=None):
    q = q.strip().lower()
    if not q:
        return []
    # ".pdf" lists PDF files, "notes .pdf" or "notes.pdf" narrows by name
    typed = re.fullmatch(r"(.*?)\s*(\.[a-z][a-z0-9]{0,7})", q)
    term, ext = (typed[1], typed[2]) if typed else (q, "")
    hits = []
    letters = re.sub(r"[\W_]+", "", term)
    quick = re.compile(".*?".join(map(re.escape, letters))).search
    for low, name, path, kind in index:
        if kinds and kind not in kinds:
            continue
        if ext and (kind != "File" or not low.endswith(ext)):
            continue
        score = (match(term, low[:-len(ext)] if ext else low, kind)
                 if kind == "App" or quick(low) else None) if term else 0
        if term and kind == "File" and (score is None or score > 1) and term in path.lower():
            if term in os.path.basename(os.path.dirname(path)).lower():
                score = 1.5
        if score is not None:
            hits.append(((buried(path, kind), score >= 2, kind != "App", score, -usage.get(path, 0), len(low)), name, path, kind))
    if ext and not term:  # extension only: most used, then newest
        hits = [((h[0][0], -usage.get(h[2], 0), -modified(h[2])), *h[1:]) for h in hits]
    results = [h[1:] for h in sorted(hits)[:50]]
    answer = calc(q)
    if answer is not None:
        results.insert(0, (f"= {answer}", answer, "Copy"))
    results.append((f"Search the web for “{q}”", q, "Web"))
    return results


ACTIONS = ["Lock", "Sleep", "Restart", "Shut down"]
MODES = [("apps", "Search apps"), ("files", "Search files and folders"),
         ("actions", "Actions"), ("clip", "Clipboard history")]


def query(q, mode, clips):
    q = q.strip()
    if mode is None:
        return search(q)
    if mode == "actions":
        return [(a, a, "Action") for a in ACTIONS if q.lower() in a.lower()]
    if mode == "clip":
        return [(" ".join(c.split())[:70], c, "Clip") for c in clips if q.lower() in c.lower()]
    kinds = ("App",) if mode == "apps" else ("File", "Folder")
    if q:
        return [r for r in search(q, kinds) if r[2] in kinds]
    items = [i for i in index if i[3] in kinds]
    if mode == "apps":
        items.sort(key=lambda i: (-usage.get(i[2], 0), i[0]))
    else:  # newest from the everyday folders
        near = tuple(str(HOME / n) for n in ("Desktop", "Documents", "Downloads"))
        items = [i for i in items if i[3] == "File" and i[2].startswith(near)]
        items.sort(key=lambda i: (-usage.get(i[2], 0), -modified(i[2])))
    return [i[1:] for i in items[:50]]


def run_action(name):
    if name == "Lock":
        ctypes.windll.user32.LockWorkStation()
    elif name == "Sleep":
        ctypes.windll.powrprof.SetSuspendState(0, 0, 0)
    else:
        subprocess.Popen(["shutdown", "/r" if name == "Restart" else "/s", "/t", "0"],
                         creationflags=0x08000000)


def remember(path):
    usage[path] = usage.get(path, 0) + 1
    try:
        USAGE_FILE.write_text(json.dumps(usage))
    except OSError:
        pass


def icon(p, mode, x, y):
    """Our own simple 22px line icons."""
    if mode == "apps":
        for dx, dy in ((0, 0), (13, 0), (0, 13), (13, 13)):
            p.drawRoundedRect(x + dx, y + dy, 9, 9, 2, 2)
    elif mode == "files":
        path = QPainterPath()
        path.moveTo(x, y + 3)
        for px, py in ((8, 3), (11, 6), (22, 6), (22, 19), (0, 19), (0, 3)):
            path.lineTo(x + px, y + py)
        p.drawPath(path)
    elif mode == "actions":
        path = QPainterPath()
        path.moveTo(x + 13, y)
        for px, py in ((4, 13), (11, 13), (9, 22), (18, 9), (11, 9), (13, 0)):
            path.lineTo(x + px, y + py)
        p.drawPath(path)
    else:
        p.drawRoundedRect(x + 7, y, 14, 17, 3, 3)
        p.drawRoundedRect(x + 1, y + 5, 14, 17, 3, 3)


ROW = 44


class Zoom(QStyledItemDelegate):
    """Grows the highlighted row inside its own space, so nothing else moves."""
    def __init__(self, view):
        super().__init__(view)
        self.view, self.level = view, {}  # row -> 0..1
        self.provider, self.icons = QFileIconProvider(), {}
        self.timer = QTimer(self, interval=15)
        self.timer.timeout.connect(self.step)

    def reset(self):
        self.level.clear()
        self.timer.start()

    def step(self):
        current, moving = -1 if self.view.scrolling else self.view.currentRow(), False
        for row in set(self.level) | {current}:
            if row < 0:
                continue
            now, goal = self.level.get(row, 0.0), float(row == current)
            now += (goal - now) * 0.2
            if abs(goal - now) < 0.01:
                now = goal
            else:
                moving = True
            self.level[row] = now
        self.view.viewport().update()
        if not moving:
            self.timer.stop()

    def icon_for(self, target, kind):
        ext = os.path.splitext(target)[1].lower()
        key = ext if kind == "File" and ext not in (".exe", ".lnk", ".url") else target
        if kind == "Folder":
            key = "folder"
        return key, self.icons.get(key)

    def load_one(self, waiting):
        while waiting:
            target, kind = waiting.pop(0)
            if kind not in ("App", "File", "Folder") or target.startswith("shell:"):
                continue
            key, found = self.icon_for(target, kind)
            if found is None:
                self.icons[key] = self.provider.icon(QFileInfo(target))
                self.view.viewport().update()
                return

    def sizeHint(self, option, index):
        return QSize(0, ROW)

    def paint(self, p, option, index):
        z = self.level.get(index.row(), 0.0)
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        inset = 8 * (1 - z)
        box = option.rect.adjusted(int(inset), 2, -int(inset), -2)
        if z > 0:
            p.setPen(QPen(QColor(255, 255, 255, int(220 * z)), 1))
            p.setBrush(QColor(255, 255, 255, int(150 * z)))
            p.drawRoundedRect(box, 13, 13)
        font = QFont("Segoe UI")
        font.setPointSizeF(12)
        font.setHintingPreference(QFont.PreferNoHinting)
        p.setFont(font)
        p.setPen(QColor(INK))
        grow = 1 + 0.2 * z
        width = int((option.rect.width() - 80) / 1.2)
        text = p.fontMetrics().elidedText(index.data(), Qt.ElideRight, width)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.translate(option.rect.left() + 16 + 6 * z, option.rect.center().y())
        p.scale(grow, grow)
        target, kind = index.data(Qt.UserRole)
        if kind in ("App", "Folder", "File"):
            if target.startswith("shell:"):  # Store apps get our own app icon
                p.setPen(QPen(QColor(INK), 1.6))
                icon(p, "apps", 0, -11)
                p.setPen(QColor(INK))
            else:
                art = self.icon_for(target, kind)[1]
                if art is not None:
                    art.paint(p, QRect(0, -12, 24, 24))
        p.drawText(34, (p.fontMetrics().ascent() - p.fontMetrics().descent()) // 2, text)
        p.restore()


class Spotlight(QWidget):
    hotkey = Signal()
    found = Signal(int, list)

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.results, self.seq, self.backdrop = [], 0, QPixmap()
        self.mode, self.armed, self.clips = None, None, []
        self.cache, self.cache_key = QPixmap(), None
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.entry = QLineEdit(self, placeholderText="Spotlight Search")
        self.entry.setGeometry(56, 8, PILL - 72, 48)
        self.list = QListWidget(self, mouseTracking=True, focusPolicy=Qt.NoFocus)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setAutoScroll(False)  # hovering must never move the list
        bar = self.list.verticalScrollBar()
        self.list.scrolling, self.pos_y = False, 0.0
        self.scroller = QTimer(self, interval=8, timerType=Qt.PreciseTimer)
        self.scroller.timeout.connect(self.scroll_step)
        self.target = 0
        self.zoom = Zoom(self.list)
        self.waiting, self.last_frame = [], 0.0
        self.loader = QTimer(self, interval=5)
        self.loader.timeout.connect(self.load_icon)
        self.list.setItemDelegate(self.zoom)
        self.list.currentRowChanged.connect(lambda _: self.zoom.timer.start())
        self.list.viewport().installEventFilter(self)
        for n, (mode, tip) in enumerate(MODES):
            button = QPushButton(self, toolTip=f"{tip}  (Ctrl+{n + 1})", focusPolicy=Qt.NoFocus)
            button.setGeometry(PILL + 10 + n * (BAR + 10), 0, BAR, BAR)
            button.clicked.connect(lambda _=False, m=mode: self.set_mode(m))
        self.fade = QPropertyAnimation(self, b"windowOpacity", duration=180,
                                       startValue=0.0, endValue=1.0)
        self.grow = QVariantAnimation(self, duration=220, easingCurve=QEasingCurve.OutCubic)
        self.grow.valueChanged.connect(lambda h: self.setFixedSize(WIDTH, h))
        self.setStyleSheet(f"""
            * {{ font-family: 'Segoe UI'; color: {INK}; background: transparent; border: none; }}
            QLineEdit {{ font-size: 22px; }}
            QListWidget {{ font-size: 16px; outline: none; }}
            QPushButton {{ border-radius: {BAR // 2}px; }}
            QPushButton:hover {{ background: rgba(255,255,255,110); }}
            QToolTip {{ background: white; }}
        """)
        self.timer = QTimer(self, singleShot=True, interval=60)  # wait for a typing pause
        self.timer.timeout.connect(self.start_search)
        self.entry.textChanged.connect(self.changed)
        self.entry.installEventFilter(self)
        self.list.itemEntered.connect(self.list.setCurrentItem)
        self.list.itemClicked.connect(lambda _: self.open())
        self.found.connect(self.fill)
        self.hotkey.connect(self.open_bar)
        QApplication.clipboard().dataChanged.connect(self.copied)
        self.fill(0, [])

    def copied(self):
        data = QApplication.clipboard().mimeData()
        # password managers mark secrets with this format: never keep those
        if any("ExcludeClipboardContent" in f for f in data.formats()):
            return
        text = data.text()
        if text.strip() and len(text) <= 10_000:
            self.clips = [text] + [c for c in self.clips if c != text][:19]

    def set_mode(self, mode):
        self.mode = None if mode == self.mode else mode
        self.entry.setPlaceholderText(dict(MODES).get(self.mode, "Spotlight Search"))
        self.changed()
        self.update()
        self.entry.setFocus()

    def changed(self):
        self.seq += 1
        self.armed = None
        self.results = []  # never open a result from an older query
        self.timer.start()

    def start_search(self):
        seq, q, mode, clips = self.seq, self.entry.text(), self.mode, list(self.clips)

        def work():
            if seq == self.seq:
                self.found.emit(seq, query(q, mode, clips))
        self.pool.submit(work)

    def fill(self, seq, results):
        if seq != self.seq:
            return
        self.results = results
        self.scroller.stop()
        self.list.scrolling = False
        self.target = 0
        self.list.clear()
        for name, target, kind in results:
            where = os.path.basename(os.path.dirname(target)) if kind in ("File", "Folder") else ""
            label = name[:60] if kind == "Clip" else f"{name[:55]}   ·  {kind}"
            self.list.addItem(label + (f" in {where}" if where else ""))
            self.list.item(self.list.count() - 1).setData(Qt.UserRole, (target, kind))
        self.list.setCurrentRow(0)
        self.list.scrollToTop()
        self.zoom.reset()
        self.waiting = [(t, k) for _, t, k in results]
        self.loader.start()
        rows = min(len(results), 8)
        self.list.setVisible(rows > 0)
        self.list.setGeometry(14, TOP + 10, WIDTH - 28, rows * ROW + 4)
        height = TOP + rows * ROW + 20 if rows else BAR
        self.grow.stop()
        if self.isVisible():
            self.grow.setStartValue(self.height())
            self.grow.setEndValue(height)
            self.grow.start()
        else:
            self.setFixedSize(WIDTH, height)
        self.update()

    def frost(self, x, y):
        """Snapshot what is behind the bar and blur it."""
        screen = QApplication.primaryScreen()
        g = screen.geometry()
        shot = screen.grabWindow(0, x - g.x(), y - g.y(), WIDTH, 460)
        small = shot.scaled(WIDTH // 16, 460 // 16, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        mid = small.scaled(WIDTH // 4, 460 // 4, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self.backdrop = mid.scaled(WIDTH, 460, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self.backdrop.setDevicePixelRatio(1)

    def glass(self, p, x, y, w, h, radius, active=False):
        path = QPainterPath()
        path.addRoundedRect(x + 1, y + 1, w - 2, h - 2, radius, radius)
        p.setClipPath(path)
        p.drawPixmap(0, 0, self.backdrop)
        p.fillPath(path, QColor(255, 242, 230, 235 if active else TINT))
        p.setClipping(False)
        edge = QLinearGradient(x, y, x + w, y + h)
        for stop, alpha in ((0, 255), (0.5, 90), (1, 220)):
            edge.setColorAt(stop, QColor(255, 255, 255, alpha))
        p.setPen(QPen(edge, 1.5))
        p.drawPath(path)

    def paintEvent(self, event):
        k = self.devicePixelRatioF()
        key = (self.height(), self.mode, self.backdrop.cacheKey(), k)
        if key != self.cache_key:
            self.cache_key = key
            self.cache = QPixmap(int(WIDTH * k), int(self.height() * k))
            self.cache.setDevicePixelRatio(k)
            self.cache.fill(Qt.transparent)
            self.draw_glass(self.cache)
        QPainter(self).drawPixmap(0, 0, self.cache)

    def draw_glass(self, surface):
        p = QPainter(surface)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.glass(p, 0, 0, PILL, BAR, BAR / 2)
        for n, (mode, _) in enumerate(MODES):
            x = PILL + 10 + n * (BAR + 10)
            self.glass(p, x, 0, BAR, BAR, BAR / 2, active=mode == self.mode)
            p.setPen(QPen(QColor(INK), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            icon(p, mode, x + BAR // 2 - 11, BAR // 2 - 11)
        p.setPen(QPen(QColor(INK), 2.2, Qt.SolidLine, Qt.RoundCap))
        p.drawEllipse(24, 22, 16, 16)
        p.drawLine(38, 36, 44, 42)
        if self.height() > TOP + 20:
            self.glass(p, 0, TOP, WIDTH, self.height() - TOP, RADIUS)

    def open_bar(self):
        threading.Thread(target=build_index, daemon=True).start()
        self.entry.clear()
        if self.mode:
            self.set_mode(self.mode)  # start with everything again
        screen = QApplication.primaryScreen().availableGeometry()
        x, y = screen.center().x() - WIDTH // 2, screen.top() + screen.height() // 5
        if not self.isVisible():
            self.frost(x, y)
        self.move(x, y)
        if not self.isVisible():
            self.setWindowOpacity(0)
            self.show()
            self.fade.start()
        self.activateWindow()
        ctypes.windll.user32.SetForegroundWindow(wintypes.HWND(int(self.winId())))
        self.entry.setFocus()

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow():
            self.hide()

    def load_icon(self):
        if self.scroller.isActive():
            return
        self.zoom.load_one(self.waiting)
        if not self.waiting:
            self.loader.stop()

    def glide(self, value):
        bar = self.list.verticalScrollBar()
        if not self.scroller.isActive():
            self.pos_y = float(bar.value())
            self.last_frame = time.monotonic()
        self.target = max(0, min(value, bar.maximum()))
        self.scroller.start()

    def scroll_step(self):
        global busy_until
        now = time.monotonic()
        busy_until = now + 0.5
        dt, self.last_frame = min(now - self.last_frame, 0.05), now
        self.pos_y += (self.target - self.pos_y) * (1 - 0.5 ** (dt / 0.055))
        if abs(self.target - self.pos_y) < 0.6:
            self.pos_y = self.target
            self.scroller.stop()
            if self.list.scrolling:  # settled: zoom the row now under the cursor
                self.list.scrolling = False
                under = self.list.indexAt(self.list.viewport().mapFromGlobal(QCursor.pos()))
                if under.isValid():
                    self.list.setCurrentRow(under.row())
            self.zoom.timer.start()
        self.list.verticalScrollBar().setValue(round(self.pos_y))

    def reveal(self):
        """Glide just far enough to show the row picked with the arrow keys."""
        rect = self.list.visualItemRect(self.list.currentItem())
        top = self.list.verticalScrollBar().value()
        below = rect.bottom() + 1 - self.list.viewport().height()
        if rect.top() < 0:
            self.glide(top + rect.top())
        elif below > 0:
            self.glide(top + below)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel:
            start = self.target if self.scroller.isActive() else self.list.verticalScrollBar().value()
            self.list.scrolling = True
            self.zoom.timer.start()
            self.glide(start - event.angleDelta().y() * 0.9)
            return True
        if event.type() != QEvent.KeyPress:
            return False
        key, ctrl = event.key(), event.modifiers() & Qt.ControlModifier
        if ctrl and Qt.Key_1 <= key <= Qt.Key_4:
            self.set_mode(MODES[key - Qt.Key_1][0])
        elif key == Qt.Key_Escape:
            self.hide()
        elif key in (Qt.Key_Down, Qt.Key_Up) and self.results:
            step = 1 if key == Qt.Key_Down else -1
            self.list.setCurrentRow((self.list.currentRow() + step) % len(self.results))
            self.reveal()
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            self.open(folder=bool(ctrl))
        elif key == Qt.Key_Q and ctrl:
            QApplication.quit()
        else:
            return False
        return True

    def open(self, folder=False):
        row = self.list.currentRow()
        if not 0 <= row < len(self.results):
            return
        _, target, kind = self.results[row]
        if kind == "Action" and target != "Lock" and self.armed != row:
            self.armed = row  # ask once more before sleep, restart or shut down
            self.list.item(row).setText(f"Press Enter again to {target.lower()}")
            return
        self.hide()
        if kind == "Action":
            run_action(target)
            return
        if kind in ("Copy", "Clip"):
            QApplication.clipboard().setText(target)
        elif kind == "Web":
            webbrowser.open("https://www.google.com/search?q=" + quote_plus(target))
        else:
            remember(target)
            try:
                if target.startswith("shell:"):
                    subprocess.Popen(["explorer.exe", target])
                else:
                    os.startfile(os.path.dirname(target) if folder else target)
            except OSError as e:
                print("Could not open:", e)


def hotkey_listener(show):
    user32 = ctypes.windll.user32
    MOD_ALT, MOD_CTRL, VK_SPACE, WM_HOTKEY = 0x1, 0x2, 0x20, 0x312
    if not user32.RegisterHotKey(None, 1, MOD_ALT, VK_SPACE):
        print("Alt+Space is taken, use Ctrl+Alt+Space")
        if not user32.RegisterHotKey(None, 1, MOD_ALT | MOD_CTRL, VK_SPACE):
            print("No hotkey available. Close the other launcher and restart.")
            show()
            return
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_HOTKEY:
            show()


def main():
    if "--wait" in sys.argv:
        time.sleep(1.5)  # let the old copy release Alt+Space
    qt = QApplication(sys.argv)
    qt.setQuitOnLastWindowClosed(False)
    bar = Spotlight()
    threading.Thread(target=hotkey_listener, args=(bar.hotkey.emit,), daemon=True).start()
    for job in (load_store_apps, watch_files):
        threading.Thread(target=job, daemon=True).start()
    tray = make_tray(bar)
    bar.open_bar()
    sys.exit(qt.exec())


if __name__ == "__main__":
    main()