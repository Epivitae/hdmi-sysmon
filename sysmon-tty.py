#!/usr/bin/env python3
"""tri system monitor - renders a live dashboard on /dev/tty1, auto-sized."""
import os, sys, re, time, signal, datetime, socket, subprocess, glob, struct, fcntl, termios

TTY = '/dev/tty1'

ESC = '\x1b'
RESET = ESC + '[0m'
BOLD = ESC + '[1m'
HIDE_CURSOR = ESC + '[?25l'
SHOW_CURSOR = ESC + '[?25h'
CLEAR = ESC + '[2J'
HOME = ESC + '[H'
FG = {
    'green': ESC + '[32m',
    'yellow': ESC + '[33m',
    'red': ESC + '[31m',
    'cyan': ESC + '[36m',
    'blue': ESC + '[34m',
    'magenta': ESC + '[35m',
    'dim': ESC + '[2m',
}
ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[a-zA-Z]')

# box inner drawing chars (unicode), with ASCII fallback
def chars():
    return dict(tl='╔', tr='╗', bl='╚', br='╝', h='═', v='║',
                lt='╠', rt='╣', fill_l='█', fill_e='░')

C = chars()


def vlen(s):
    return len(ANSI_RE.sub('', s))


def read(path, default=''):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return default


def term_size():
    try:
        fd = os.open(TTY, os.O_RDONLY)
        buf = fcntl.ioctl(fd, termios.TIOCGWINSZ, b'\x00' * 8)
        rows, cols = struct.unpack('hh', buf[:4])
        os.close(fd)
        if rows > 0 and cols > 0:
            return rows, cols
    except Exception:
        pass
    # fallback: stty
    try:
        out = subprocess.run(['stty', '-F', TTY, 'size'], capture_output=True, text=True).stdout.split()
        return int(out[0]), int(out[1])
    except Exception:
        return 24, 80


def pad_line(content, inner_w):
    n = inner_w - vlen(content)
    return C['v'] + content + (' ' * max(0, n)) + C['v']


def section(title, inner_w):
    """带标题的区块分隔线 ╠══ title ══╣，视觉宽度与数据行一致。"""
    label = ' ' + title + ' '
    left = max(0, (inner_w - len(label)) // 2)
    right = max(0, inner_w - left - len(label))
    return C['lt'] + C['h'] * left + FG['cyan'] + BOLD + label + RESET + C['h'] * right + C['rt']


def bar(pct, width):
    pct = max(0.0, min(100.0, pct))
    n = int(round(width * pct / 100.0))
    return C['fill_l'] * n + C['fill_e'] * (width - n)


def lvl_color(pct):
    if pct < 50:
        return 'green'
    if pct < 80:
        return 'yellow'
    return 'red'


def human_speed(bps):
    if bps < 1024:
        return '%6.0f B/s' % bps
    if bps < 1024 ** 2:
        return '%6.1f KB/s' % (bps / 1024)
    return '%6.2f MB/s' % (bps / 1024 ** 2)


def cpu_sample():
    # 返回 [(total, idle), ...]：索引0为总和，其后为每个核心(cpu0..cpuN)
    result = []
    for line in read('/proc/stat', '').split('\n'):
        parts = line.split()
        if not parts or not parts[0].startswith('cpu'):
            continue
        vals = [int(x) for x in parts[1:]]
        if not vals:
            continue
        result.append((sum(vals), vals[3] + vals[4]))
    return result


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
    return used / 1024 / 1024, total / 1024 / 1024, used / total * 100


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
    return used / 1024 / 1024, total / 1024 / 1024, used / total * 100


def get_temp():
    order = ('x86_pkg_temp', 'TCPU', 'acpitz', 'GEN1')
    found = {}
    for p in glob.glob('/sys/class/thermal/thermal_zone*'):
        t = read(p + '/type', '')
        v = read(p + '/temp', '')
        if v and t in order:
            found[t] = int(v) / 1000
    for name in order:
        if name in found:
            return found[name]
    return 0.0


def get_disk():
    st = os.statvfs('/')
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - free
    return used / 1024 ** 3, total / 1024 ** 3, used / total * 100


def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('192.168.1.1', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        out = subprocess.run(['hostname', '-I'], capture_output=True, text=True).stdout.split()
        return out[0] if out else 'N/A'


CPU_INFO = None


def get_cpu_info():
    global CPU_INFO
    if CPU_INFO:
        return CPU_INFO
    model = 'unknown'
    cores = 0
    for line in read('/proc/cpuinfo', '').split('\n'):
        if 'model name' in line:
            full = line.split(':', 1)[1].strip()
            m = re.search(r'(N\d{4}|i\d-\d{4}[A-Z]?|Ryzen[^@]*)', full)
            name = m.group(1).strip() if m else full.split('CPU')[-1].strip()[:14]
            freq = full.split('@')[-1].strip() if '@' in full else ''
            model = name + (' @ ' + freq if freq else '')
        if line.startswith('processor'):
            cores += 1
    CPU_INFO = (model, cores)
    return CPU_INFO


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
    name = fields.get('ID', '')
    ver = fields.get('VERSION_ID', '')
    if name and ver:
        _OS_INFO = name.capitalize() + ' ' + ver
    else:
        pretty = fields.get('PRETTY_NAME', read('/proc/sys/kernel/osrelease', 'linux'))
        _OS_INFO = pretty[:16]
    return _OS_INFO


class NetMon:
    def __init__(self, iface='enp1s0'):
        self.iface = iface
        self.rx = self.tx = 0
        self.t = 0
        self.rxs = self.txs = 0.0

    def update(self):
        rx = int(read('/sys/class/net/%s/statistics/rx_bytes' % self.iface, '0') or 0)
        tx = int(read('/sys/class/net/%s/statistics/tx_bytes' % self.iface, '0') or 0)
        now = time.time()
        if self.t:
            dt = now - self.t
            if dt > 0:
                inst_rx = max(0, (rx - self.rx) / dt)
                inst_tx = max(0, (tx - self.tx) / dt)
                # 指数平滑，避免高频刷新时网速跳动
                self.rxs = self.rxs * 0.7 + inst_rx * 0.3
                self.txs = self.txs * 0.7 + inst_tx * 0.3
        self.rx, self.tx, self.t = rx, tx, now


class CpuMon:
    """用约 1 秒的采样窗口计算总体与各核利用率，并做指数平滑。"""
    WINDOW = 1.0  # 秒

    def __init__(self):
        self.prev = None
        self.prev_t = 0.0
        self.total_pct = 0.0
        self.core_pcts = []

    def update(self):
        cur = cpu_sample()  # [总, cpu0, cpu1, ...]
        now = time.time()
        if self.prev is not None and now - self.prev_t >= self.WINDOW:
            def pct(i):
                dt = cur[i][0] - self.prev[i][0]
                di = cur[i][1] - self.prev[i][1]
                return max(0.0, min(100.0, (1 - di / dt) * 100)) if dt > 0 else 0.0
            inst_total = pct(0)
            inst_cores = [pct(i) for i in range(1, len(cur))]
            # 指数平滑：新值占 40%
            self.total_pct = self.total_pct * 0.6 + inst_total * 0.4
            if len(self.core_pcts) == len(inst_cores):
                self.core_pcts = [a * 0.6 + b * 0.4 for a, b in zip(self.core_pcts, inst_cores)]
            else:
                self.core_pcts = inst_cores
            self.prev = cur
            self.prev_t = now
        elif self.prev is None:
            self.prev = cur
            self.prev_t = now
        return self.total_pct, self.core_pcts


def render(net, cpumon, rows, cols, do_clear=False):
    cpu_pct, core_pcts = cpumon.update()

    mem_used, mem_total, mem_pct = get_mem()
    sw_used, sw_total, sw_pct = get_swap()
    temp = get_temp()
    temp_pct = min(100.0, temp / 105.0 * 100)
    disk_used, disk_total, disk_pct = get_disk()
    net.update()
    up_s = float(read('/proc/uptime', '0 0').split()[0])
    d = int(up_s // 86400)
    h = int(up_s % 86400 // 3600)
    m = int(up_s % 3600 // 60)
    la = read('/proc/loadavg', '').split()
    load = ' '.join(la[:3])
    procs = la[3] if len(la) > 3 else '?'
    ip = get_ip()
    now = datetime.datetime.now().strftime('%Y-%m-%d  %H:%M:%S')
    model, cores = get_cpu_info()

    # full-screen geometry: box spans full terminal width, full height
    # 最右一列留空：写满整行会让 vt 控制台在行尾换行滚动，顶掉上边框
    inner_w = cols - 3
    bar_w = max(6, min(20, inner_w - 40))

    lines = []
    lines.append(C['tl'] + C['h'] * inner_w + C['tr'])

    # centered title
    title = FG['cyan'] + BOLD + '  T R I   M O N I T O R  ' + RESET
    tpad = (inner_w - vlen(title)) // 2
    lines.append(pad_line(' ' * tpad + title, inner_w))
    # clock under title
    clock = FG['cyan'] + now + RESET
    clock_pad = (inner_w - vlen(clock)) // 2
    lines.append(pad_line(' ' * clock_pad + clock, inner_w))

    def metric(label, pct, extra):
        c = FG[lvl_color(pct)]
        return ' %-5s %s%s%s %5.1f%%  %s' % (label, c, bar(pct, bar_w), RESET, pct, extra)

    # ---- CPU block: total shown in section title, 4 cores in 2x2 grid ----
    cpu_title = 'CPU %5.1f%%  %s %dC' % (cpu_pct, model, cores)
    lines.append(section(cpu_title, inner_w))
    cbw = max(6, min(20, (inner_w - 22) // 2))
    shown = (core_pcts + [0.0] * 4)[:4]

    def core_cell(i):
        pct = shown[i]
        c = FG[lvl_color(pct)]
        return ' C%d %s%s%s %5.1f%%' % (i, c, bar(pct, cbw), RESET, pct)

    lines.append(pad_line(core_cell(0) + core_cell(1), inner_w))
    lines.append(pad_line(core_cell(2) + core_cell(3), inner_w))

    # ---- RESOURCES ----
    lines.append(section('RESOURCES', inner_w))
    lines.append(pad_line(metric('MEM', mem_pct, '%.1f / %.1f GB' % (mem_used, mem_total)), inner_w))
    if sw_total > 0:
        lines.append(pad_line(metric('SWAP', sw_pct, '%.1f / %.1f GB' % (sw_used, sw_total)), inner_w))
    else:
        sw_free = pad_line(' SWAP  ' + FG['dim'] + 'none' + RESET, inner_w)
        lines.append(sw_free)
    lines.append(pad_line(metric('TEMP', temp_pct, '%.0f C  crit 105C' % temp), inner_w))
    lines.append(pad_line(metric('DISK', disk_pct, '%.0f / %.0f GB  root' % (disk_used, disk_total)), inner_w))

    # ---- NETWORK ----
    lines.append(section('NETWORK', inner_w))
    lines.append(pad_line(' NET  %-8s D %s  U %s' % (net.iface, FG['green'] + human_speed(net.rxs) + RESET, FG['yellow'] + human_speed(net.txs) + RESET), inner_w))
    lines.append(pad_line(' IP   %-15s GW 192.168.1.1' % ip, inner_w))
    wifi_state = 'down' if read('/sys/class/net/wlp2s0/operstate', 'down') == 'down' else 'up'
    lines.append(pad_line(' WIFI  Intel 3165  [%s]' % wifi_state, inner_w))

    # ---- SYSTEM ----
    lines.append(section('SYSTEM', inner_w))
    lines.append(pad_line(' UPTIME %dd %02dh %02dm   LOAD %s' % (d, h, m, load), inner_w))
    lines.append(pad_line(' HOST  %s   KERNEL %s' % (socket.gethostname(), read('/proc/sys/kernel/osrelease', '')), inner_w))
    lines.append(pad_line(' OS    %s   PROCS %s' % (get_os_info(), procs), inner_w))

    lines.append(C['bl'] + C['h'] * inner_w + C['br'])

    # trim/pad to exactly rows lines
    while len(lines) > rows:
        lines.pop(len(lines) - 2)
    while len(lines) < rows:
        lines.insert(len(lines) - 1, pad_line('', inner_w))

    # 闪烁修复：不清屏，用绝对光标定位逐行覆盖。
    # 每行恰好 cols-1 宽（右留一列空），不写第 66 列 => 不触发行尾换行滚动；
    # 也不用 ESC[K（它会连右边框一起擦掉）。旧内容靠整行覆盖清除。
    # 仅尺寸变化时清屏一次，避免旧布局残影。
    out = CLEAR if do_clear else ''
    for i, line in enumerate(lines, 1):
        out += ESC + '[%d;1H' % i + line
    # 帧末把光标移回左上角(不产生换行，不滚动)
    out += HOME + HIDE_CURSOR
    return out


def main():
    rows, cols = term_size()
    tty = open(TTY, 'w', buffering=1, encoding='utf-8', errors='replace')

    def cleanup(*args):
        try:
            tty.write(SHOW_CURSOR + RESET)
            tty.close()
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)
    tty.write(HIDE_CURSOR)
    net = NetMon()
    cpumon = CpuMon()
    last_size = (rows, cols)
    try:
        while True:
            cur = term_size()
            do_clear = False
            if cur != last_size:
                rows, cols = cur
                last_size = cur
                do_clear = True
            frame = render(net, cpumon, rows, cols, do_clear)
            tty.write(frame)
            tty.flush()
            time.sleep(0.12)  # ~8fps 刷新
    except Exception as e:
        tty.write(SHOW_CURSOR + RESET + '\nmonitor error: %s\n' % e)
    finally:
        try:
            tty.write(SHOW_CURSOR + RESET)
            tty.close()
        except Exception:
            pass


if __name__ == '__main__':
    main()
