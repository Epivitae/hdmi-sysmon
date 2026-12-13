#!/usr/bin/env python3
"""tri HDMI dashboard — a pixel-perfect 800x480 panel drawn straight to /dev/fb0.

Keeps the data set of the original tty monitor (CPU, RAM/SWAP, TEMP, DISK,
NET, IP/GW, WiFi, uptime, load, host/kernel/OS, procs, clock) and renders it
with antialiased type, gradient bars, history sparklines, a disk donut and a
temperature gauge.

Modes:
  (default)      run forever, painting the framebuffer
  --shot FILE    render one PNG frame (no framebuffer access, for design work)
  --restore      put tty1 back into text mode (used by systemd ExecStopPost)
"""
import os
import sys
import re
import time
import math
import signal
import socket
import struct
import fcntl
import glob
import datetime
import subprocess
from collections import deque, OrderedDict

from PIL import Image, ImageDraw, ImageFont, ImageFilter

# ---------------------------------------------------------------- geometry
W, H = 800, 480
FB_PATH = '/dev/fb0'
TTY_PATH = '/dev/tty1'

CPU_BOX = (16, 80, 508, 268)
MEM_BOX = (520, 80, 784, 204)
TEMP_BOX = (520, 212, 784, 300)
NET_BOX = (16, 276, 508, 412)
DISK_BOX = (520, 308, 784, 412)
FOOT_Y = 424
PULSE_BOX = (7, 16, 43, 52)

# ---------------------------------------------------------------- palette
BG_TOP = (12, 19, 29)
BG_BOT = (5, 8, 13)
CARD_TOP = (17, 26, 38)
CARD_BOT = (12, 19, 29)
BORDER = (31, 45, 62)
TRACK = (33, 46, 62)

TEXT = (235, 243, 250)
SUB = (164, 180, 197)
MUT = (121, 138, 156)
DIM = (84, 100, 118)

SKY = (56, 189, 248)
MINT = (52, 211, 153)
VIOLET = (167, 139, 250)
AMBER = (251, 191, 36)
RED = (248, 113, 113)

FONT_DIR = '/usr/share/fonts/truetype/dejavu'

# ---------------------------------------------------------------- utilities


def read(path, default=''):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return default


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def lerp(c1, c2, t):
    t = clamp(t)
    return (int(c1[0] + (c2[0] - c1[0]) * t),
            int(c1[1] + (c2[1] - c1[1]) * t),
            int(c1[2] + (c2[2] - c1[2]) * t))


def shade(c, t):
    return lerp(c, (0, 0, 0), t)


_fonts = {}


def F(size, weight='regular', mono=False):
    key = (size, weight, mono)
    f = _fonts.get(key)
    if f is None:
        base = 'DejaVuSansMono' if mono else 'DejaVuSans'
        if weight == 'bold':
            base += '-Bold'
        f = ImageFont.truetype('%s/%s.ttf' % (FONT_DIR, base), size)
        _fonts[key] = f
    return f


_text_cache = OrderedDict()
_TEXT_CACHE_MAX = 700


def _text_sprite(s, size, color, weight, mono):
    key = (s, size, color, weight, mono)
    sp = _text_cache.get(key)
    if sp is not None:
        _text_cache.move_to_end(key)
        return sp
    f = F(size, weight, mono)
    adv = f.getlength(s)
    asc, desc = f.getmetrics()
    pad = 2
    im = Image.new('RGBA', (int(math.ceil(adv)) + 2 * pad, asc + desc + 2),
                   (0, 0, 0, 0))
    ImageDraw.Draw(im).text((pad, asc + 1), s, font=f,
                            fill=tuple(color) + (255,), anchor='ls')
    sp = (im, adv, asc + 1, pad)
    _text_cache[key] = sp
    if len(_text_cache) > _TEXT_CACHE_MAX:
        _text_cache.popitem(last=False)
    return sp


def txt(d, xy, s, size=10, color=SUB, weight='regular', anchor='ls', mono=False):
    im, adv, asc, pad = _text_sprite(s, size, color, weight, mono)
    x, y = xy
    if 'r' in anchor:
        x -= adv
    elif 'm' in anchor:
        x -= adv / 2.0
    d._image.paste(im, (int(round(x - pad)), int(round(y - asc))), im)


_grads = {}


def vgrad(w, h, top, bottom):
    key = ('v', w, h, top, bottom)
    img = _grads.get(key)
    if img is None:
        img = Image.new('RGB', (1, h))
        px = img.load()
        for y in range(h):
            px[0, y] = lerp(top, bottom, y / max(1, h - 1))
        img = img.resize((w, h), Image.NEAREST)
        _grads[key] = img
    return img


def hgrad(w, h, stops):
    key = ('h', w, h, tuple(stops))
    img = _grads.get(key)
    if img is None:
        img = Image.new('RGB', (w, 1))
        px = img.load()
        for x in range(w):
            t = x / max(1, w - 1)
            c = stops[0][1]
            for i in range(1, len(stops)):
                p0, c0 = stops[i - 1]
                p1, c1 = stops[i]
                if t <= p1:
                    c = lerp(c0, c1, (t - p0) / max(1e-6, p1 - p0))
                    break
                c = c1
            px[x, 0] = c
        img = img.resize((w, h), Image.NEAREST)
        _grads[key] = img
    return img


def spaced(d, xy, s, size, color, tracking=1.4, align='left', weight='bold'):
    f = F(size, weight)
    x = xy[0]
    widths = [f.getlength(ch) for ch in s]
    total = sum(widths) + tracking * max(0, len(s) - 1)
    if align == 'right':
        x -= total
    elif align == 'center':
        x -= total / 2.0
    for ch, w in zip(s, widths):
        txt(d, (x, xy[1]), ch, size, color, weight)
        x += w + tracking
    return total


def glow_sprite(w, h, color, alpha):
    key = ('glow', w, h, color, alpha)
    img = _grads.get(key)
    if img is not None:
        return img
    img = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx, cy = w / 2.0, h / 2.0
    steps = 40
    for i in range(steps, 0, -1):
        r = (min(cx, cy) - 2) * i / steps
        a = int(alpha * (1 - i / steps) ** 2.2)
        if a <= 0:
            continue
        d.ellipse([cx - r, cy - r * 0.6, cx + r, cy + r * 0.6],
                  fill=color + (a,))
    img = img.filter(ImageFilter.GaussianBlur(20))
    _grads[key] = img
    return img


class SHP:
    """Supersampled RGBA sprites: cards, bars, rings, gauges."""

    @staticmethod
    def sprite(img, box, fn, scale=3):
        x0, y0, x1, y1 = [int(v) for v in box]
        w, h = x1 - x0, y1 - y0
        if w <= 0 or h <= 0:
            return
        layer = Image.new('RGBA', (w * scale, h * scale), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        fn(layer, d, scale)
        layer = layer.resize((w, h), Image.BILINEAR)
        img.paste(layer, (x0, y0), layer)

    @classmethod
    def card(cls, img, box, radius=14):
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        s = 2

        def fn(layer, d, sc):
            mask = Image.new('L', (w * sc, h * sc), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, w * sc - 1, h * sc - 1], radius=radius * sc, fill=255)
            layer.paste(vgrad(w * sc, h * sc, CARD_TOP, CARD_BOT).convert('RGBA'),
                        (0, 0), mask)
            d.rounded_rectangle([0, 0, w * sc - 1, h * sc - 1],
                                radius=radius * sc, outline=BORDER + (255,),
                                width=sc)
            d.line([(radius * sc, sc), ((w - radius) * sc, sc)],
                   fill=(46, 63, 82, 255), width=sc)

        cls.sprite(img, box, fn, scale=s)

    @classmethod
    def bar(cls, img, box, pct, color, track=TRACK):
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        r = h / 2.0
        pct = clamp(pct / 100.0)
        fw = (w - 2) * pct
        if 0 < fw < 1:
            fw = 1

        def fn(layer, d, sc):
            d.rounded_rectangle([0, 0, w * sc - 1, h * sc - 1], radius=r * sc,
                                fill=track + (255,))
            if fw > 0:
                d.rounded_rectangle([0, 0, max(1, int(fw * sc)) - 1, h * sc - 1],
                                    radius=r * sc, fill=color + (255,))

        cls.sprite(img, box, fn, scale=2)

    @classmethod
    def gauge(cls, img, box, pct, stops, marker=True):
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        pct = clamp(pct)

        def fn(layer, d, sc):
            mask = Image.new('L', (w * sc, h * sc), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, w * sc - 1, h * sc - 1], radius=h * sc / 2.0, fill=255)
            layer.paste(hgrad(w * sc, h * sc, stops).convert('RGBA'), (0, 0), mask)
            if marker:
                mx = pct * (w * sc - 1)

                def clampx(v):
                    return max(2 * sc, min(w * sc - 2 * sc, v))
                d.rectangle([clampx(mx - sc), 0, clampx(mx + sc), h * sc - 1],
                            fill=(255, 255, 255, 255))

        cls.sprite(img, box, fn, scale=2)

    @classmethod
    def donut(cls, img, cx, cy, radius, width, pct, color):
        pct = clamp(pct / 100.0)
        pad = width + 4
        box = (cx - radius - pad, cy - radius - pad,
               cx + radius + pad, cy + radius + pad)

        def fn(layer, d, sc):
            cx_, cy_ = (box[2] - box[0]) / 2.0 * sc, (box[3] - box[1]) / 2.0 * sc
            rr = (radius - width / 2.0) * sc
            wd = width * sc
            bb = [cx_ - rr, cy_ - rr, cx_ + rr, cy_ + rr]
            d.arc(bb, start=0, end=360, fill=TRACK + (255,), width=wd)
            if pct <= 0:
                return
            end = 90 - 360 * pct
            d.arc(bb, start=end, end=90, fill=color + (255,), width=wd)
            for ang in (90, end):
                a = math.radians(ang)
                px = cx_ + rr * math.cos(a)
                py = cy_ - rr * math.sin(a)
                d.ellipse([px - wd / 2.0, py - wd / 2.0,
                           px + wd / 2.0, py + wd / 2.0], fill=color + (255,))

        cls.sprite(img, box, fn, scale=2)


# ---------------------------------------------------------------- metrics
class CpuMon:
    """1 s sampling window with exponential smoothing, per core."""

    def __init__(self):
        self.prev = None
        self.total_pct = 0.0
        self.core_pcts = []

    def sample(self):
        cur = []
        for line in read('/proc/stat', '').split('\n'):
            parts = line.split()
            if not parts or not parts[0].startswith('cpu'):
                continue
            vals = [int(x) for x in parts[1:]]
            if vals:
                cur.append((sum(vals), vals[3] + vals[4]))
        if self.prev is not None and len(cur) == len(self.prev):
            def pct(i):
                dt = cur[i][0] - self.prev[i][0]
                di = cur[i][1] - self.prev[i][1]
                return 100.0 * (1 - di / dt) if dt > 0 else 0.0
            self.total_pct = self.total_pct * 0.5 + clamp(pct(0) / 100.0) * 100 * 0.5
            inst = [clamp(pct(i) / 100.0) * 100 for i in range(1, len(cur))]
            if len(self.core_pcts) == len(inst):
                self.core_pcts = [a * 0.5 + b * 0.5
                                  for a, b in zip(self.core_pcts, inst)]
            else:
                self.core_pcts = inst
        self.prev = cur
        return self.total_pct, self.core_pcts


class NetMon:
    def __init__(self, iface='enp1s0'):
        self.iface = iface
        self.rx = self.tx = 0
        self.t = 0.0
        self.rxs = self.txs = 0.0

    def sample(self):
        rx = int(read('/sys/class/net/%s/statistics/rx_bytes' % self.iface, '0') or 0)
        tx = int(read('/sys/class/net/%s/statistics/tx_bytes' % self.iface, '0') or 0)
        now = time.time()
        if self.t:
            dt = now - self.t
            if dt > 0:
                self.rxs = self.rxs * 0.55 + max(0.0, (rx - self.rx) / dt) * 0.45
                self.txs = self.txs * 0.55 + max(0.0, (tx - self.tx) / dt) * 0.45
        self.rx, self.tx, self.t = rx, tx, now
        return self.rxs, self.txs


def human_rate(bps):
    if bps >= 1024 ** 2:
        return '%.1f' % (bps / 1024 ** 2), 'MB/s'
    if bps >= 1024:
        return '%.1f' % (bps / 1024), 'KB/s'
    return '%.0f' % bps, 'B/s'


def get_mem():
    d = {}
    for line in read('/proc/meminfo', '').split('\n'):
        if ':' in line:
            k, v = line.split(':', 1)
            try:
                d[k.strip()] = int(v.strip().split()[0])
            except Exception:
                pass
    total = d.get('MemTotal', 1)
    avail = d.get('MemAvailable', d.get('MemFree', 0))
    used = total - avail
    return used / 1048576.0, total / 1048576.0, used / total * 100


def get_swap():
    d = {}
    for line in read('/proc/meminfo', '').split('\n'):
        if ':' in line:
            k, v = line.split(':', 1)
            try:
                d[k.strip()] = int(v.strip().split()[0])
            except Exception:
                pass
    total = d.get('SwapTotal', 0)
    free = d.get('SwapFree', 0)
    if total <= 0:
        return 0.0, 0.0, 0.0
    used = total - free
    return used / 1048576.0, total / 1048576.0, used / total * 100


def get_temp():
    # reading some ACPI zones (GEN1) blocks for tens of ms, so read only the
    # type files first and then fetch the temperature of the best match only
    order = ('x86_pkg_temp', 'TCPU', 'acpitz', 'GEN1')
    zones = {}
    for p in glob.glob('/sys/class/thermal/thermal_zone*'):
        zones[read(p + '/type', '')] = p
    for name in order:
        p = zones.get(name)
        if p:
            v = read(p + '/temp', '')
            if v:
                try:
                    return int(v) / 1000.0
                except Exception:
                    pass
    return 0.0


def get_bt_connected():
    try:
        out = subprocess.run(
            ['bluetoothctl', 'devices', 'Connected'],
            capture_output=True, text=True, timeout=1.0).stdout
        return 'Device ' in out
    except Exception:
        return False


def get_wifi_connected():
    return read('/sys/class/net/wlp2s0/operstate', 'down') == 'up'


def get_bt_vol():
    try:
        env = os.environ.copy()
        env.update({
            'LC_ALL': 'C',
            'LANG': 'C',
            'HOME': '/root',
            'XDG_RUNTIME_DIR': '/run/user/0',
            'PULSE_SERVER': 'unix:/run/user/0/pulse/native',
        })
        out = subprocess.run(
            ['pactl', 'list', 'sinks'],
            capture_output=True, text=True, env=env, timeout=1.0).stdout
        in_bt = False
        mute = False
        for line in out.splitlines():
            s = line.strip()
            if s.startswith('Name:'):
                in_bt = 'bluez_sink' in s
                mute = False
            elif in_bt and s.startswith('Mute:'):
                mute = 'yes' in s.lower()
            elif in_bt and s.startswith('Volume:'):
                m = re.search(r'(\d+)%', s)
                if m:
                    return int(m.group(1)), mute
    except Exception:
        pass
    return None, False


def get_disk(path='/'):
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - free
        return used / 1024 ** 3, total / 1024 ** 3, (used / total * 100) if total else 0.0
    except Exception:
        return 0.0, 0.0, 0.0


def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('192.168.1.1', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        out = subprocess.run(['hostname', '-I'], capture_output=True,
                             text=True).stdout.split()
        return out[0] if out else 'N/A'


def get_gateway(default='192.168.1.1'):
    try:
        for line in read('/proc/net/route', '').split('\n')[1:]:
            f = line.split()
            if len(f) >= 3 and f[1] == '00000000':
                return socket.inet_ntoa(struct.pack('<I', int(f[2], 16)))
                # noqa
    except Exception:
        pass
    return default


def default_iface(default='enp1s0'):
    try:
        for line in read('/proc/net/route', '').split('\n')[1:]:
            f = line.split()
            if len(f) >= 2 and f[1] == '00000000':
                return f[0]
    except Exception:
        pass
    return default


_CPU_INFO = None


def get_cpu_info():
    global _CPU_INFO
    if _CPU_INFO:
        return _CPU_INFO
    model, freq, cores = 'unknown', '', 0
    for line in read('/proc/cpuinfo', '').split('\n'):
        if 'model name' in line:
            full = line.split(':', 1)[1].strip()
            m = re.search(r'(N\d{4}|i\d-\d{4}[A-Z]?|Ryzen[^@]*)', full)
            model = m.group(1).strip() if m else full.split('CPU')[-1].strip()[:14]
            if '@' in full:
                freq = full.split('@')[-1].strip()
        if line.startswith('processor'):
            cores += 1
    _CPU_INFO = (model, freq, cores)
    return _CPU_INFO


_OS_INFO = None


def get_os_info():
    global _OS_INFO
    if _OS_INFO:
        return _OS_INFO
    fields = {}
    for line in read('/etc/os-release', '').split('\n'):
        if '=' in line:
            k, v = line.split('=', 1)
            fields[k.strip()] = v.strip().strip('"')
    pretty = fields.get('PRETTY_NAME') or (
        (fields.get('ID', '') + ' ' + fields.get('VERSION_ID', '')).strip())
    _OS_INFO = re.sub(r'\s*\(.*?\)', '', pretty).replace(' GNU/Linux', '').strip() or 'Linux'
    return _OS_INFO


class Metrics:
    def __init__(self):
        self.iface = default_iface()
        self.cpu = CpuMon()
        self.net = NetMon(self.iface)
        self.last_sample = 0.0
        self.cpu_pct = 0.0
        self.core_pcts = [0.0] * 4
        self.mem_used = self.mem_total = 0.0
        self.mem_pct = 0.0
        self.swap_used = self.swap_total = 0.0
        self.swap_pct = 0.0
        self.temp = 0.0
        self.disk_used = self.disk_total = 0.0
        self.disk_pct = 0.0
        self.data_used = self.data_total = 0.0
        self.data_pct = 0.0
        self.rx = self.tx = 0.0
        self.load = ('0.00', '0.00', '0.00')
        self.procs = 0
        self.uptime = 0.0
        self.bt_connected = False
        self.wifi_connected = False
        self.bt_vol = None
        self.bt_mute = False
        self.ip = get_ip()
        self.gw = get_gateway()
        self.wifi = read('/sys/class/net/wlp2s0/operstate', 'down')
        self.host = (read('/etc/hostname', 'tri').split('.')[0] or 'tri')
        self.kernel = read('/proc/sys/kernel/osrelease', 'linux')
        self.os_name = get_os_info()
        self.model, self.freq, self.cores = get_cpu_info()
        self.cpu_hist = deque(maxlen=60)
        self.rx_hist = deque(maxlen=60)
        self.tx_hist = deque(maxlen=60)

    def sample(self, force=False):
        now = time.time()
        if not force and now - self.last_sample < 0.95:
            return False
        self.last_sample = now
        self.cpu_pct, self.core_pcts = self.cpu.sample()
        if not self.core_pcts:
            self.core_pcts = [0.0]
        self.mem_used, self.mem_total, self.mem_pct = get_mem()
        self.swap_used, self.swap_total, self.swap_pct = get_swap()
        self.temp = get_temp()
        self.disk_used, self.disk_total, self.disk_pct = get_disk('/')
        self.data_used, self.data_total, self.data_pct = get_disk('/data')
        self.rx, self.tx = self.net.sample()
        la = read('/proc/loadavg', '').split()
        if len(la) >= 4:
            self.load = tuple(la[:3])
            try:
                self.procs = int(la[3].split('/')[-1])
            except Exception:
                self.procs = 0
        self.uptime = float(read('/proc/uptime', '0 0').split()[0])
        self.wifi_connected = get_wifi_connected()
        self.bt_vol, self.bt_mute = get_bt_vol()
        self.bt_connected = (self.bt_vol is not None) or get_bt_connected()
        self.ip = get_ip()
        self.gw = get_gateway()
        self.wifi = read('/sys/class/net/wlp2s0/operstate', 'down')
        self.cpu_hist.append(self.cpu_pct)
        self.rx_hist.append(self.rx)
        self.tx_hist.append(self.tx)
        return True


def temp_color(t):
    if t >= 80:
        return RED
    if t >= 65:
        return AMBER
    return MINT


def fmt_uptime(sec):
    d = int(sec // 86400)
    h = int(sec % 86400 // 3600)
    m = int(sec % 3600 // 60)
    if d:
        return '%dd %02dh' % (d, h)
    if h:
        return '%dh %02dm' % (h, m)
    return '%dm' % m


# ---------------------------------------------------------------- renderer
class Renderer:
    def __init__(self, m):
        self.m = m
        self._cn_fonts = {}
        self._base = self._build_base()

    def cn(self, size):
        f = self._cn_fonts.get(size)
        if f is None:
            f = ImageFont.truetype(
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
                size, index=2)
            self._cn_fonts[size] = f
        return f

    def _draw_card(self, img, box, accent, radius=16):
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        s = 2

        def fn(layer, d, sc):
            mask = Image.new('L', (w * sc, h * sc), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, w * sc - 1, h * sc - 1], radius=radius * sc, fill=255)
            layer.paste(
                vgrad(w * sc, h * sc, (22, 34, 53), (14, 23, 37)).convert('RGBA'),
                (0, 0), mask)
            # Subtle colored top accent bar clipped to card
            bar_w = 56 * sc
            bx0 = 18 * sc
            d.rounded_rectangle(
                [bx0, 0, bx0 + bar_w, 3 * sc],
                radius=2 * sc, fill=accent + (230,))
            # Crisp border + top specular highlight
            d.rounded_rectangle(
                [0, 0, w * sc - 1, h * sc - 1],
                radius=radius * sc, outline=(36, 54, 79, 255), width=sc)
            d.line(
                [(radius * sc, sc), ((w - radius) * sc, sc)],
                fill=(58, 82, 114, 190), width=sc)

        SHP.sprite(img, box, fn, scale=s)

    def _build_base(self):
        img = vgrad(W, H, (10, 17, 30), (6, 10, 18))
        # Subtle ambient glow behind header & cards
        g1 = glow_sprite(420, 140, (56, 189, 248), 26)
        img.paste(g1, (-40, -50), g1)
        g2 = glow_sprite(380, 140, (167, 139, 250), 20)
        img.paste(g2, (420, -45), g2)

        # Header divider line
        d = ImageDraw.Draw(img)
        d.line([(16, 64), (W - 16, 64)], fill=(28, 43, 64), width=1)

        # Card geometry (2 balanced rows, 800x480)
        self.CPU_CARD = (14, 74, 416, 282)
        self.MEM_CARD = (428, 74, 604, 282)
        self.TMP_CARD = (616, 74, 786, 282)
        self.RX_CARD = (14, 294, 266, 466)
        self.TX_CARD = (278, 294, 530, 466)
        self.DSK_CARD = (542, 294, 786, 466)

        self._draw_card(img, self.CPU_CARD, (56, 189, 248))
        self._draw_card(img, self.MEM_CARD, (167, 139, 250))
        self._draw_card(img, self.TMP_CARD, (251, 191, 36))
        self._draw_card(img, self.RX_CARD, (56, 189, 248))
        self._draw_card(img, self.TX_CARD, (52, 211, 153))
        self._draw_card(img, self.DSK_CARD, (52, 211, 153))

        # Subtle vertical divider inside CPU card between overall and 4 cores
        d = ImageDraw.Draw(img)
        d.line([(194, 122), (194, 266)], fill=(32, 49, 72), width=1)
        return img

    @staticmethod
    def _grad_bar(img, box, pct, c_start, c_end, track=(29, 43, 62)):
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        r = h / 2.0
        p = clamp(pct / 100.0)
        fw = int(round(w * p))
        if p > 0 and fw < h:
            fw = min(w, max(4, fw))

        def fn(layer, d, sc):
            d.rounded_rectangle(
                [0, 0, w * sc - 1, h * sc - 1],
                radius=r * sc, fill=track + (255,))
            if fw > 0:
                fws = max(2, int(fw * sc))
                mask = Image.new('L', (fws, h * sc), 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    [0, 0, fws - 1, h * sc - 1],
                    radius=min(r * sc, fws / 2.0), fill=255)
                grad = hgrad(fws, h * sc, [(0.0, c_start), (1.0, c_end)]).convert('RGBA')
                layer.paste(grad, (0, 0), mask)

        SHP.sprite(img, box, fn, scale=2)

    @staticmethod
    def _wifi_icon(img, cx, cy, color):
        box = (cx - 15, cy - 12, cx + 15, cy + 12)

        def fn(layer, d, sc):
            mx = 15 * sc
            by = 19 * sc
            lw = max(2, int(2.3 * sc))
            for r in (16 * sc, 11 * sc, 6 * sc):
                d.arc([mx - r, by - r, mx + r, by + r],
                      start=228, end=312, fill=color + (255,), width=lw)
            dr = 2.0 * sc
            d.ellipse([mx - dr, by - dr, mx + dr, by + dr], fill=color + (255,))

        SHP.sprite(img, box, fn, scale=3)

    @staticmethod
    def _bt_icon(img, cx, cy, color):
        box = (cx - 11, cy - 12, cx + 11, cy + 12)

        def fn(layer, d, sc):
            mx = 11 * sc
            top, mid, bot = 3 * sc, 12 * sc, 21 * sc
            rx, lx = 17 * sc, 5.5 * sc
            lw = max(2, int(2.1 * sc))
            pts = [
                (lx, mid - 4.2 * sc),
                (rx, mid + 4.2 * sc),
                (mx, bot),
                (mx, top),
                (rx, mid - 4.2 * sc),
                (lx, mid + 4.2 * sc),
            ]
            d.line(pts, fill=color + (255,), width=lw, joint='curve')

        SHP.sprite(img, box, fn, scale=3)

    def render(self, now):
        m = self.m
        img = self._base.copy()
        d = ImageDraw.Draw(img)

        white = (244, 249, 255)
        soft = (182, 200, 222)
        muted = (128, 148, 172)
        cyan = (56, 189, 248)
        cyan_d = (14, 140, 214)
        mint = (52, 211, 153)
        mint_d = (16, 163, 127)
        violet = (176, 148, 255)
        violet_d = (124, 92, 232)
        amber = (251, 191, 36)
        amber_d = (234, 138, 18)
        red = (251, 113, 133)
        red_d = (225, 65, 88)

        def en(x, y, s, size, color=white, anchor='lm', mono=False):
            d.text((x, y), s, font=F(size, 'bold', mono), fill=color, anchor=anchor)

        def zh(x, y, s, size, color=white, anchor='lm'):
            d.text((x, y), s, font=self.cn(size), fill=color, anchor=anchor)

        # ---------------- Header ----------------
        d.ellipse((19, 28, 31, 40), fill=mint)
        en(44, 34, m.host, 32, white, 'lm')

        # IP badge pill
        ip_w = int(F(22, 'bold').getlength(m.ip))
        host_w = int(F(32, 'bold').getlength(m.host))
        px0 = 56 + host_w
        d.rounded_rectangle(
            (px0, 17, px0 + ip_w + 22, 51), 10,
            fill=(20, 33, 52), outline=(38, 58, 84), width=1)
        en(px0 + 11, 34, m.ip, 22, soft, 'lm')

        # Uptime
        up_str = fmt_uptime(m.uptime)
        zh(318, 33, '运行', 22, muted, 'lm')
        en(370, 35, up_str, 24, soft, 'lm')

        # Wireless status icons (WiFi + Bluetooth: lit when connected, gray when idle)
        off_c = (74, 90, 112)
        wifi_c = mint if m.wifi_connected else off_c
        bt_c = (96, 165, 250) if m.bt_connected else off_c
        self._wifi_icon(img, 508, 34, wifi_c)
        self._bt_icon(img, 542, 34, bt_c)
        if m.bt_vol is not None:
            vtxt = '静音' if m.bt_mute else '%d%%' % m.bt_vol
            vc = red if m.bt_mute else (96, 165, 250)
            zh(556, 34, vtxt, 17, vc, 'lm')

        # Clock
        en(784, 34, time.strftime('%H:%M:%S', time.localtime(now)), 36, white, 'rm')

        # ---------------- Row 1: CPU (4 cores) ----------------
        cx0, cy0, cx1, cy1 = self.CPU_CARD
        cpu_c = red if m.cpu_pct >= 90 else amber if m.cpu_pct >= 80 else cyan
        zh(cx0 + 18, cy0 + 27, '处理器', 24, cpu_c, 'lm')

        # Subtle model/4-core badge on top right of CPU card
        badge = '%s · 4核' % (m.model if m.model != 'unknown' else 'CPU')
        bw = int(self.cn(16).getlength(badge))
        d.rounded_rectangle(
            (cx1 - bw - 34, cy0 + 13, cx1 - 14, cy0 + 41), 8,
            fill=(24, 39, 60), outline=(42, 63, 90), width=1)
        zh(cx1 - 24, cy0 + 27, badge, 16, soft, 'rm')

        # Left side: overall CPU big number + sparkline
        cpu_val = '%.0f' % m.cpu_pct
        c_size = 54 if len(cpu_val) > 2 else 62
        vw = F(c_size, 'bold').getlength(cpu_val)
        uw = F(26, 'bold').getlength('%')
        left = cx0 + 95 - (vw + uw + 3) / 2
        en(left, cy0 + 112, cpu_val, c_size, white, 'ls')
        en(left + vw + 3, cy0 + 112, '%', 26, cpu_c, 'ls')

        spark(img, (cx0 + 18, cy0 + 132, cx0 + 168, cy0 + 190),
              list(m.cpu_hist), cpu_c, vmax=100, fill_a=45)

        # Right side: 4 individual cores (C0..C3)
        cores = list(m.core_pcts[:4])
        while len(cores) < 4:
            cores.append(0.0)
        rx0 = cx0 + 194
        for idx, cp in enumerate(cores):
            ry = cy0 + 62 + idx * 36
            if cp >= 90:
                c0, c1, tc = red_d, red, red
            elif cp >= 70:
                c0, c1, tc = amber_d, amber, amber
            else:
                c0, c1, tc = cyan_d, cyan, white
            en(rx0, ry + 6, 'C%d' % idx, 18, muted, 'lm')
            self._grad_bar(img, (rx0 + 34, ry, cx1 - 80, ry + 13), cp, c0, c1)
            en(cx1 - 14, ry + 6, '%d%%' % round(cp), 19, tc, 'rm')

        # ---------------- Row 1: Memory ----------------
        mx0, my0, mx1, my1 = self.MEM_CARD
        mcx = (mx0 + mx1) // 2
        if m.mem_pct >= 92:
            mc, mc0 = red, red_d
        elif m.mem_pct >= 85:
            mc, mc0 = amber, amber_d
        else:
            mc, mc0 = violet, violet_d
        zh(mx0 + 18, my0 + 27, '内存', 24, mc, 'lm')

        mv = '%.0f' % m.mem_pct
        ms = 50 if len(mv) > 2 else 58
        mw = F(ms, 'bold').getlength(mv)
        muw = F(24, 'bold').getlength('%')
        mleft = mcx - (mw + muw + 3) / 2
        en(mleft, my0 + 116, mv, ms, white, 'ls')
        en(mleft + mw + 3, my0 + 116, '%', 24, mc, 'ls')

        self._grad_bar(img, (mx0 + 18, my0 + 138, mx1 - 18, my0 + 150),
                       m.mem_pct, mc0, mc)
        en(mcx, my0 + 178, '%.1f / %.0fG' % (m.mem_used, m.mem_total),
           21, soft, 'mm')

        # ---------------- Row 1: Temp ----------------
        tx0, ty0, tx1, ty1 = self.TMP_CARD
        tcx = (tx0 + tx1) // 2
        if m.temp >= 80:
            tc, tstatus = red, '过热'
        elif m.temp >= 65:
            tc, tstatus = amber, '偏高'
        else:
            tc, tstatus = mint, '正常'
        zh(tx0 + 18, ty0 + 27, '温度', 24, tc, 'lm')

        tv = '%.0f' % m.temp if m.temp else '--'
        ts = 50 if len(tv) > 2 else 58
        tw = F(ts, 'bold').getlength(tv)
        tuw = F(24, 'bold').getlength('°C')
        tleft = tcx - (tw + tuw + 2) / 2
        en(tleft, ty0 + 116, tv, ts, white, 'ls')
        en(tleft + tw + 2, ty0 + 116, '°C', 24, tc, 'ls')

        SHP.gauge(img, (tx0 + 18, ty0 + 138, tx1 - 18, ty0 + 150),
                  clamp((m.temp - 20.0) / 75.0),
                  [(0.0, mint), (0.55, amber), (1.0, red)], marker=True)
        zh(tcx, ty0 + 178, tstatus, 22, tc, 'mm')

        # ---------------- Row 2: Download & Upload ----------------
        for box, name, arrow, rate, hist, col in (
            (self.RX_CARD, '下载', '↓', m.rx, m.rx_hist, cyan),
            (self.TX_CARD, '上传', '↑', m.tx, m.tx_hist, mint),
        ):
            bx0, by0, bx1, by1 = box
            zh(bx0 + 18, by0 + 27, name, 24, col, 'lm')
            en(bx0 + 72, by0 + 28, arrow, 22, col, 'lm')

            val, unit = human_rate(rate)
            en(bx1 - 70, by0 + 64, val, 36, white, 'rs')
            en(bx1 - 64, by0 + 64, unit, 19, col, 'ls')

            vmax = max(1024.0, max(hist, default=0.0) * 1.15)
            spark(img, (bx0 + 16, by0 + 82, bx1 - 16, by1 - 14),
                  list(hist), col, vmax=vmax, fill_a=42)

        # ---------------- Row 2: Disks (/ and /data) ----------------
        dx0, dy0, dx1, dy1 = self.DSK_CARD
        top_pct = max(m.disk_pct, m.data_pct)
        d_title_c = red if top_pct >= 92 else amber if top_pct >= 85 else mint
        zh(dx0 + 18, dy0 + 26, '磁盘', 24, d_title_c, 'lm')

        disks = [
            ('/', m.disk_used, m.disk_total, m.disk_pct),
            ('/data', m.data_used, m.data_total, m.data_pct),
        ]
        for idx, (mnt, used, total, pct) in enumerate(disks):
            ry = dy0 + 64 + idx * 54
            if pct >= 92:
                dc, dc0 = red, red_d
            elif pct >= 85:
                dc, dc0 = amber, amber_d
            else:
                dc, dc0 = mint, mint_d
            en(dx0 + 18, ry, mnt, 19, white, 'lm')
            mnt_w = int(F(19, 'bold').getlength(mnt))
            en(dx0 + 26 + mnt_w, ry + 1, '%.0f/%.0fG' % (used, total),
               17, muted, 'lm')
            en(dx1 - 16, ry, '%d%%' % round(pct), 21, dc, 'rm')
            self._grad_bar(img, (dx0 + 18, ry + 16, dx1 - 18, ry + 27),
                           pct, dc0, dc)

        return img

    def pulse(self, img, now, ox=0, oy=0):
        phase = (now % 2.6) / 2.6
        pad = 15
        layer = Image.new('RGBA', (pad * 2, pad * 2), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        cx = cy = pad
        r = 4.5 + 8.5 * phase
        ld.ellipse([cx - r, cy - r, cx + r, cy + r],
                   outline=MINT + (int(95 * (1 - phase) ** 1.4),), width=1)
        ld.ellipse([cx - 7, cy - 7, cx + 7, cy + 7], fill=MINT + (14,))
        img.paste(layer, (25 - ox - pad, 34 - oy - pad), layer)

def _spark_layer(img, box, series, vmax, scale=1.5):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    sw, sh = int(w * scale), int(h * scale)
    layer = Image.new('RGBA', (sw, sh), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for i in range(1, 4):
        yy = sh * i / 4.0
        ld.line([(0, yy), (sw, yy)], fill=(255, 255, 255, 10), width=1)
    for vals, col, fill_a, lw in series:
        if len(vals) < 2:
            continue
        n = len(vals)
        pts = []
        for i, v in enumerate(vals):
            xx = (sw - 1) * i / (n - 1)
            yy = (sh - 3) - (sh - 8) * clamp(v / vmax)
            pts.append((xx, yy))
        ld.polygon(pts + [(sw - 1, sh), (0, sh)], fill=col + (fill_a,))
        ld.line(pts, fill=col + (225,), width=max(1, int(round(lw * scale))),
                joint='curve')
        ld.ellipse([pts[-1][0] - 2 * scale, pts[-1][1] - 2 * scale,
                    pts[-1][0] + 2 * scale, pts[-1][1] + 2 * scale],
                   fill=col + (255,))
    layer = layer.resize((w, h), Image.LANCZOS)
    img.paste(layer, (x0, y0), layer)


def spark(img, box, values, color, vmax=100, fill_a=40):
    _spark_layer(img, box, [(values, color, fill_a, 2)], vmax)


def spark2(img, box, a, b, ca, cb, vmax):
    _spark_layer(img, box, [(b, cb, 14, 1), (a, ca, 30, 2)], vmax)


# ---------------------------------------------------------------- framebuffer
class Framebuffer:
    def __init__(self, path=FB_PATH):
        self.fd = os.open(path, os.O_RDWR)
        v = fcntl.ioctl(self.fd, 0x4600, b'\0' * 160)
        (self.w, self.h) = struct.unpack_from('II', v, 0)
        self.bpp = struct.unpack_from('I', v, 24)[0]
        f = fcntl.ioctl(self.fd, 0x4602, b'\0' * 128)
        self.stride = struct.unpack_from('I', f, 48)[0]
        self.smem_len = struct.unpack_from('I', f, 24)[0]
        if self.stride < self.w * 4:
            self.stride = self.w * 4
        import mmap
        self.mm = mmap.mmap(self.fd, self.smem_len, mmap.MAP_SHARED,
                            mmap.PROT_READ | mmap.PROT_WRITE)

    def show(self, img):
        if img.size != (self.w, self.h):
            img = img.resize((self.w, self.h), Image.LANCZOS)
        data = img.tobytes('raw', 'BGRX')
        if self.stride == self.w * 4:
            self.mm[:len(data)] = data
        else:
            row = self.w * 4
            for y in range(self.h):
                off = y * self.stride
                self.mm[off:off + row] = data[y * row:(y + 1) * row]

    def blit(self, box, img):
        x0, y0, x1, y1 = [int(v) for v in box]
        w, h = x1 - x0, y1 - y0
        data = img.tobytes('raw', 'BGRX')
        row = w * 4
        for yy in range(h):
            off = (y0 + yy) * self.stride + x0 * 4
            self.mm[off:off + row] = data[yy * row:(yy + 1) * row]

    def unblank(self):
        try:
            with open('/sys/class/graphics/fb0/blank') as f:
                if f.read().strip() not in ('', '0'):
                    fcntl.ioctl(self.fd, 0x4611, 0)
        except Exception:
            pass


# ---------------------------------------------------------------- tty / vt
def open_tty():
    return open(TTY_PATH, 'wb', buffering=0)


def set_kd(fd, graphics):
    try:
        fcntl.ioctl(fd, 0x4B3A, 1 if graphics else 0)  # KDSETMODE
        return True
    except Exception:
        return False


def restore_tty():
    try:
        tty = open_tty()
        set_kd(tty.fileno(), False)
        tty.write(b'\x1b[0m\x1b[2J\x1b[H\x1b[?25h')
        tty.flush()
        tty.close()
    except Exception:
        pass


# ---------------------------------------------------------------- main
def active_vt():
    return read('/sys/class/tty/tty0/active', 'tty1')


def run_fb():
    try:
        fb = Framebuffer()
    except Exception as e:
        # no usable framebuffer: fall back to the old ANSI console dashboard
        sys.stderr.write('framebuffer unavailable (%s), falling back to tty\n' % e)
        tty_app = '/usr/local/bin/sysmon-tty.py'
        if os.path.exists(tty_app):
            os.execv('/usr/bin/python3', ['/usr/bin/python3', tty_app])
        raise
    m = Metrics()
    r = Renderer(m)
    tty = open_tty()
    set_kd(tty.fileno(), True)
    tty.write(b'\x1b[?25l\x1b[9;0]')
    tty.flush()

    stop = {'v': False}

    def bye(*_):
        stop['v'] = True

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)

    m.sample(force=True)
    frame = None
    last_unblank = 0.0
    try:
        while not stop['v']:
            now = time.time()
            if active_vt() != 'tty1':
                # someone switched away: do not paint over another VT
                frame = None
                time.sleep(0.5)
                continue
            # data frame only when a fresh sample landed (~1 Hz);
            # the pulse keeps animating over a cheap copy in between.
            if m.sample() or frame is None:
                frame = r.render(now)
                fb.show(frame)
            # only the 36x36 status-dot corner is repainted between data
            # frames, so the pulse animates at high fps for almost no cost
            x0, y0, x1, y1 = PULSE_BOX
            reg = frame.crop(PULSE_BOX)
            r.pulse(reg, now, ox=x0, oy=y0)
            fb.blit(PULSE_BOX, reg)
            if now - last_unblank > 5:
                fb.unblank()
                last_unblank = now
            time.sleep(0.11)
    finally:
        try:
            tty.write(b'\x1b[?25h')
            tty.flush()
        except Exception:
            pass
        set_kd(tty.fileno(), False)
        tty.close()


def apply_demo(m):
    m.cpu_pct = 63.4
    m.core_pcts = [100.0, 42.8, 88.1, 100.0]
    m.mem_used, m.mem_total, m.mem_pct = 6.9, 7.6, 90.8
    m.swap_used, m.swap_total, m.swap_pct = 2.5, 4.0, 62.5
    m.temp = 82.0
    m.disk_used, m.disk_total, m.disk_pct = 53.9, 56.0, 96.2
    m.data_used, m.data_total, m.data_pct = 48.2, 117.0, 41.2
    m.rx, m.tx = 12.4 * 1048576, 3.1 * 1048576
    m.load = ('3.52', '2.98', '2.10')
    m.procs = 512
    m.uptime = 3 * 86400 + 4 * 3600 + 12 * 60
    m.wifi = 'down'
    import random
    random.seed(7)
    m.cpu_hist.clear()
    for i in range(60):
        m.cpu_hist.append(45 + 35 * math.sin(i / 7.0) + random.uniform(-6, 6))
    m.rx_hist.clear(); m.tx_hist.clear()
    for i in range(60):
        m.rx_hist.append(abs(9e6 * math.sin(i / 9.0 + 1)) + random.uniform(0, 2e6))
        m.tx_hist.append(abs(2.5e6 * math.cos(i / 11.0)) + random.uniform(0, 8e5))


def run_shot(path, demo=False):
    m = Metrics()
    m.sample(force=True)
    time.sleep(1.05)
    m.sample(force=True)
    if demo:
        apply_demo(m)
    r = Renderer(m)
    img = r.render(time.time())
    r.pulse(img, 0.65)
    img.save(path)
    print('wrote', path, img.size)


def main():
    if '--restore' in sys.argv:
        restore_tty()
        return
    if '--shot' in sys.argv:
        i = sys.argv.index('--shot')
        out = sys.argv[i + 1] if len(sys.argv) > i + 1 else '/tmp/sysmon.png'
        run_shot(out, '--demo' in sys.argv)
        return
    run_fb()


if __name__ == '__main__':
    main()
