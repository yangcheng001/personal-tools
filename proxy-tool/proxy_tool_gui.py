#!/usr/bin/env python3
"""内网服务器借助本机代理访问外网的小工具。

原理：
    服务器(内网) --http_proxy--> 本机监听地址:端口 --TCP 透传--> 公司/本地代理 --> 外网

界面配置服务器连接信息后，工具会：
    1. 自动识别本机与服务器同网段的地址作为监听地址；
    2. 自动读取 Windows 系统代理作为上游代理；
    3. 在本机启动 TCP 转发；
    4. SSH 登录服务器，把 http_proxy/https_proxy 写入 ~/.bashrc；
    5. 在服务器上测试访问外网，证书问题会提示更新 CA。

注意：程序关闭或点「停止代理」后映射停止，服务器上的代理配置需一并还原。
"""
import json
import queue
import shlex
import socket
import threading
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

import paramiko

APP_TITLE = "服务器外网代理配置工具"
MAX_SESSIONS = 10
CONNECT_TIMEOUT = 15
BEGIN_MARK = "# >>> server-proxy (managed) >>>"
END_MARK = "# <<< server-proxy <<<"
TEST_URL = "https://www.google.com"

# 在服务器上（root）仅为当前登录用户开启 AllowTcpForwarding：
# 追加 Match User 块，用 sshd -T -C user=... 校验该用户生效值，失败自动回滚。
SSHD_FIX_SCRIPT = r'''
set -u
USER_NAME="${1:-}"
CFG=/etc/ssh/sshd_config
SSHD=$(command -v sshd 2>/dev/null || echo /usr/sbin/sshd)
if [ -z "$USER_NAME" ]; then
  echo "[修复] 未指定用户名"
  exit 2
fi
if [ ! -f "$CFG" ]; then
  echo "[修复] 未找到 $CFG"
  exit 2
fi
if [ ! -x "$SSHD" ]; then
  echo "[修复] 未找到 sshd 可执行文件"
  exit 2
fi

# 该用户当前的实际生效值（-C 会套用 Match 规则）
eff() {
  "$SSHD" -T -C user="$USER_NAME" 2>/dev/null \
    | awk '/^allowtcpforwarding /{print $2; exit}'
}

if [ "$(eff)" = "yes" ]; then
  echo "[修复] 用户 $USER_NAME 的 AllowTcpForwarding 已是 yes，无需修改"
  exit 0
fi

BAK="/tmp/sshd_config.bak.$(date +%s)"
cp -a "$CFG" "$BAK" || { echo "[修复] 备份失败"; exit 2; }

# 只在文件末尾追加该用户的 Match 块，不改动全局配置
{
  echo ""
  echo "Match User $USER_NAME"
  echo "    AllowTcpForwarding yes"
} >> "$CFG"

# 用 sshd 自身解析结果校验该用户的生效值，未生效则回滚
VAL=$(eff)
if [ "$VAL" != "yes" ]; then
  cp -a "$BAK" "$CFG"
  echo "[修复] 校验失败（用户生效值：${VAL:-未知}），已回滚。"
  echo "[修复] 可能已有针对该用户的 Match 规则且设置为 no，需管理员手工调整。"
  exit 3
fi

# reload（不断开现有连接）
if systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null \
   || service sshd reload 2>/dev/null || service ssh reload 2>/dev/null; then
  echo "[修复] 已为用户 $USER_NAME 开启 AllowTcpForwarding，sshd 已重载"
elif [ -f /run/sshd.pid ] && kill -HUP "$(cat /run/sshd.pid)" 2>/dev/null; then
  echo "[修复] 已为用户 $USER_NAME 开启 AllowTcpForwarding，已向 sshd 发送 HUP"
else
  echo "[修复] 配置已修改，但无法自动重载 sshd，请手动执行：systemctl reload sshd"
  exit 4
fi
echo "[修复] 原配置备份：$BAK"
'''


# ---------------- 本机环境探测 ----------------

def parse_proxy_server(value):
    """解析 Windows ProxyServer，支持 'host:port'、'http=..;https=..'、带 scheme。"""
    if not value:
        return None
    parts = {}
    for item in str(value).split(";"):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            key, val = item.split("=", 1)
            parts[key.strip().lower()] = val.strip()
        else:
            parts["http"] = item
    raw = parts.get("https") or parts.get("http")
    if not raw:
        return None
    raw = raw.replace("http://", "").replace("https://", "").rstrip("/")
    if ":" in raw:
        host, port = raw.rsplit(":", 1)
        try:
            return host, int(port)
        except ValueError:
            return None
    return raw, 8080


def detect_system_proxy():
    """优先读 Windows 系统代理，其次读环境变量。返回 (host, port) 或 None。"""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        if enabled:
            value, _ = winreg.QueryValueEx(key, "ProxyServer")
            parsed = parse_proxy_server(value)
            if parsed:
                return parsed
    except OSError:
        pass

    import os

    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        parsed = parse_proxy_server(os.environ.get(name))
        if parsed:
            return parsed
    return None


def detect_local_ip(server_ip):
    """得到本机访问服务器时使用的源地址（无需真正发包）。"""
    if not server_ip:
        return ""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((server_ip, 22))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


# ---------------- 本机 TCP 转发 ----------------

class Forwarder:
    def __init__(
        self, listen_ip, listen_port, target_host, target_port, log, verbose_log=None
    ):
        self.listen_ip = listen_ip
        self.listen_port = listen_port
        self.target = (target_host, target_port)
        self.log = log
        # 每个连接的接入/断开只在「详细日志」打开时输出
        self.verbose_log = verbose_log or log
        self.sock = None
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.conns = set()
        self.thread = None

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.listen_ip, self.listen_port))
            sock.listen(50)
            sock.settimeout(0.5)
        except OSError as exc:
            sock.close()
            raise RuntimeError(
                f"监听 {self.listen_ip}:{self.listen_port} 失败：{exc}"
            ) from exc
        self.sock = sock
        # 端口填 0 时由系统自动分配，后续日志与远端配置都要用实际端口
        self.listen_port = sock.getsockname()[1]
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()
        self.log(
            f"[映射] 监听 {self.listen_ip}:{self.listen_port} "
            f"-> {self.target[0]}:{self.target[1]}\n"
        )

    def _accept_loop(self):
        while not self.stopping.is_set():
            try:
                client, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle, args=(client, addr), daemon=True
            ).start()

    def _handle(self, client, addr):
        try:
            upstream = socket.create_connection(self.target, timeout=10)
        except OSError as exc:
            self.log(f"[映射] 连接上游 {self.target[0]}:{self.target[1]} 失败：{exc}\n")
            client.close()
            return
        with self.lock:
            self.conns.update({client, upstream})
        self.verbose_log(f"[映射] {addr[0]} 接入\n")
        # 双向各用一个线程搬运，任一端关闭即结束
        t1 = threading.Thread(target=self._pump, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=self._pump, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        for sock in (client, upstream):
            try:
                sock.close()
            except OSError:
                pass
            with self.lock:
                self.conns.discard(sock)
        self.verbose_log(f"[映射] {addr[0]} 断开\n")

    @staticmethod
    def _pump(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (src, dst):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def stop(self):
        self.stopping.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        with self.lock:
            for sock in list(self.conns):
                try:
                    sock.close()
                except OSError:
                    pass
            self.conns.clear()
        self.log("[映射] 已停止\n")


class TempListener:
    """临时 TCP 监听，仅用于可达性探测；接受连接后保持，探测结束统一关闭。"""

    def __init__(self, ip, port):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((ip, port))
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        # port 传 0 时由系统分配，探测要用实际端口
        self.port = self.sock.getsockname()[1]
        self.stop_event = threading.Event()
        self.conns = []
        self.lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                self.conns.append(conn)

    def stop(self):
        self.stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass
        with self.lock:
            for conn in self.conns:
                try:
                    conn.close()
                except OSError:
                    pass
            self.conns.clear()


# ---------------- 远端配置脚本 ----------------

def env_block(listen_ip, listen_port, no_proxy):
    proxy = f"http://{listen_ip}:{listen_port}"
    defaults = no_proxy.replace('"', "")
    return "\n".join(
        [
            BEGIN_MARK,
            f'export http_proxy="{proxy}"',
            'export https_proxy="$http_proxy"',
            'export HTTP_PROXY="$http_proxy"',
            'export HTTPS_PROXY="$http_proxy"',
            # 保留用户已有的 no_proxy/NO_PROXY，合并后去重（两者常被设置成同样内容）
            '__sp_np="${no_proxy:-}${NO_PROXY:+${no_proxy:+,}$NO_PROXY}"',
            "__sp_np=$(printf '%s' \"$__sp_np\" | tr ',' '\\n' "
            "| awk 'NF && !seen[$0]++ { printf \"%s%s\", (n++ ? \",\" : \"\"), $0 }')",
            # 缺少本机回环地址时再补上
            f'case ",$__sp_np," in *,{defaults},*) ;; '
            f'*) __sp_np="${{__sp_np:+$__sp_np,}}{defaults}" ;; esac',
            'export no_proxy="$__sp_np"',
            'export NO_PROXY="$__sp_np"',
            'unset __sp_np',
            END_MARK,
        ]
    )


def strip_block_snippet():
    return (
        "f=\"$HOME/.bashrc\"\n"
        "[ -f \"$f\" ] || exit 0\n"
        f"sed -i '/{BEGIN_MARK}/,/{END_MARK}/d' \"$f\"\n"
    )


def remote_script(action, listen_ip="", listen_port=0, no_proxy=""):
    if action == "uninstall":
        return strip_block_snippet() + 'echo "[远端] 已移除代理配置"\n'
    warn = (
        "if grep -qE '^[[:space:]]*export[[:space:]]+(http_proxy|HTTP_PROXY)=' "
        '"$HOME/.bashrc" 2>/dev/null; then\n'
        "  echo '[远端] 提示：~/.bashrc 里已有 http_proxy 配置，"
        "本工具写入的配置排在其后，会覆盖该值；停止代理后恢复原来的配置'\n"
        "fi\n"
    )
    return (
        strip_block_snippet()
        + warn
        + "cat >> \"$HOME/.bashrc\" <<'PROXY_EOF'\n"
        + env_block(listen_ip, listen_port, no_proxy)
        + "\nPROXY_EOF\n"
        + 'echo "[远端] 已写入 ~/.bashrc"\n'
    )


def run_remote_bash(client, snippet, timeout=30, args=""):
    """把脚本 base64 后交给远端 bash 执行，避免引号/换行问题。"""
    import base64

    data = base64.b64encode(snippet.encode("utf-8")).decode("ascii")
    cmd = f"echo {data} | base64 -d | bash {args}".rstrip()
    _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    return stdout.channel.recv_exit_status(), out, err


def run_remote_sudo_bash(client, snippet, password, timeout=90, args=""):
    """把脚本写到远端临时文件，再以 sudo 执行。

    密码通过 stdin 传给 sudo -S，不依赖 sudo -v 的时间戳缓存（部分系统按会话/
    进程记录，换会话就失效）；执行前用 sudo -l 预检该命令是否被策略放行，
    未放行时返回 126，调用方据此提示手工配置方式。
    """
    import base64
    import time

    data = base64.b64encode(snippet.encode("utf-8")).decode("ascii")
    path = f"/tmp/sp-fix-{int(time.time() * 1000)}.sh"
    _, stdout, stderr = client.exec_command(f"echo {data} | base64 -d > {path}", timeout=30)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    if stdout.channel.recv_exit_status() != 0:
        return 126, out, f"写入临时脚本失败：{err.strip()}"
    try:
        # 预检：密码正确且 sudoers 允许这条命令才继续（企业机器常只放行特定命令）
        check = f"sudo -S -p '' -l bash {path} {args}".rstrip()
        stdin, stdout, stderr = client.exec_command(check, timeout=30)
        stdin.write(password + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        stdout.read()
        err = stderr.read().decode("utf-8", "replace")
        if stdout.channel.recv_exit_status() != 0:
            return 126, "", err.strip() or "sudo 未放行该命令"

        run = f"sudo -S -p '' bash {path} {args}".rstrip()
        stdin, stdout, stderr = client.exec_command(run, timeout=timeout)
        stdin.write(password + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return stdout.channel.recv_exit_status(), out, err
    finally:
        try:
            client.exec_command(f"rm -f {path}")
        except Exception:
            pass


# ---------------- GUI ----------------

class Session:
    """一个服务器的配置与运行状态；切换标签时整体切换。"""

    def __init__(self, name):
        self.name = name
        self.data = {
            "host": "",
            "port": "22",
            "user": "",
            "password": "",
            "mode": "direct",
            "listen_ip": "",
            "listen_port": "7000",
            "remote_port": "7899",
            "proxy_host": "",
            "proxy_port": "8080",
            "test_url": TEST_URL,
        }
        self.worker = None
        self.busy = False
        self.forwarder = None
        self.tunnel_client = None
        self.tunnel_port = None
        self.tunnel_cfg = None
        self.want_tunnel = False
        self.remote_configured = False
        self.active = None
        self.probe_cfg = None
        self.status = "就绪"
        self.closed = False
        self.logs = []


class TabStrip(tk.Canvas):
    """自绘标签条：每个标签内是「名称 + ×」，末尾单独一个「＋」标签。

    vista 主题下 ttk.Notebook 的 bbox() 恒返回 0，无法把关闭按钮放进标签，
    因此这里直接用 Canvas 绘制，配色与 Windows 经典标签一致。
    """

    FONT = ("Microsoft YaHei UI", 9)
    TOP_GAP = 3
    PAD = 11
    CLOSE_W = 18
    GAP = 2
    PLUS_W = 30

    C_BG = "#f5f5f5"
    C_BORDER = "#c9c9c9"
    C_TAB = "#f0f0f0"
    C_TAB_ACTIVE = "#ffffff"
    C_TEXT = "#333333"
    C_CLOSE = "#8a8a8a"
    C_CLOSE_HOT = "#c42b1c"

    def __init__(self, master, on_select, on_close, on_add, **kw):
        super().__init__(
            master, height=30, highlightthickness=0, bd=0, bg=self.C_BG, **kw
        )
        self.on_select = on_select
        self.on_close = on_close
        self.on_add = on_add
        self.names = []
        self.selected = 0
        self._boxes = []
        self.plus_x = 0
        self.plus_w = self.PLUS_W
        self._hot_close = None
        self.font = tkfont.Font(family=self.FONT[0], size=self.FONT[1])
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hot(None))
        self.bind("<Configure>", lambda _e: self.redraw())

    # ---- 对外接口 ----
    def set_tabs(self, names, selected):
        self.names = list(names)
        self.selected = selected
        self._hot_close = None
        self.redraw()

    def select(self, index):
        if 0 <= index < len(self.names):
            self.selected = index
            self.redraw()

    # ---- 布局 ----
    def _layout(self, width):
        natural = [
            self.font.measure(name) + self.PAD * 2 + self.CLOSE_W
            for name in self.names
        ]
        avail = max(10, width - self.PLUS_W - self.GAP)
        if self.names and sum(natural) > avail:
            each = max(46, avail // len(self.names))
            widths = [each] * len(self.names)
        else:
            widths = natural
        boxes, x = [], 0
        for w in widths:
            boxes.append((x, w))
            x += w
        self.plus_x = x + self.GAP
        self.plus_w = max(22, min(self.PLUS_W, width - self.plus_x - 1))
        return boxes

    def _fit(self, name, width):
        if width <= 0:
            return ""
        if self.font.measure(name) <= width:
            return name
        while name and self.font.measure(name + "…") > width:
            name = name[:-1]
        return (name + "…") if name else ""

    # ---- 绘制 ----
    def redraw(self):
        self.delete("all")
        width = max(self.winfo_width(), 10)
        height = max(self.winfo_height(), 30)
        bottom = height - 1
        top = self.TOP_GAP
        self._boxes = self._layout(width)
        # 整条分隔线，选中标签的白色底边会把它盖住
        self.create_line(0, bottom, width, bottom, fill=self.C_BORDER)
        for i, (x, w) in enumerate(self._boxes):
            active = i == self.selected
            tag = f"tab_{i}"
            self.create_polygon(
                x, bottom,
                x + 2, top + 3,
                x + 6, top,
                x + w - 6, top,
                x + w - 2, top + 3,
                x + w, bottom,
                fill=self.C_TAB_ACTIVE if active else self.C_TAB,
                outline=self.C_BORDER,
                tags=(tag,),
            )
            if active:
                # 盖住底边，让选中标签与下方内容连成一体
                self.create_line(
                    x + 1, bottom, x + w - 1, bottom,
                    fill=self.C_TAB_ACTIVE, tags=(tag,),
                )
            text_w = w - self.PAD * 2 - self.CLOSE_W
            self.create_text(
                x + self.PAD, (top + bottom) // 2,
                text=self._fit(self.names[i], text_w),
                anchor="w", fill=self.C_TEXT, font=self.FONT, tags=(tag,),
            )
            self.create_text(
                x + w - self.CLOSE_W // 2 - 3, (top + bottom) // 2,
                text="×",
                fill=self.C_CLOSE_HOT if self._hot_close == i else self.C_CLOSE,
                font=(self.FONT[0], 10),
                tags=(f"close_{i}",),
            )
        px, pw = self.plus_x, self.plus_w
        self.create_polygon(
            px, bottom,
            px + 2, top + 3,
            px + 6, top,
            px + pw - 6, top,
            px + pw - 2, top + 3,
            px + pw, bottom,
            fill=self.C_TAB, outline=self.C_BORDER, tags=("plus",),
        )
        self.create_text(
            px + pw // 2, (top + bottom) // 2,
            text="＋", fill=self.C_TEXT, font=(self.FONT[0], 10), tags=("plus",),
        )

    # ---- 交互 ----
    def _hit(self, x, y):
        """按坐标判断点中了什么：('close', i) / ('tab', i) / ('plus', None)。"""
        if y < 0 or y > self.winfo_height():
            return None
        for i, (bx, bw) in enumerate(self._boxes):
            if bx <= x < bx + bw:
                if x >= bx + bw - self.CLOSE_W - 4:
                    return ("close", i)
                return ("tab", i)
        if self.plus_x <= x < self.plus_x + self.plus_w:
            return ("plus", None)
        return None

    def _on_click(self, event):
        hit = self._hit(event.x, event.y)
        if not hit:
            return
        kind, index = hit
        if kind == "close":
            self.on_close(index)
        elif kind == "tab":
            self.on_select(index)
        else:
            self.on_add()

    def _on_motion(self, event):
        hit = self._hit(event.x, event.y)
        hot = hit[1] if hit and hit[0] == "close" else None
        self._set_hot(hot)

    def _set_hot(self, hot):
        if hot == self._hot_close:
            return
        self._hot_close = hot
        self.redraw()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("720x660")
        self.resizable(False, False)
        self.sessions = [Session("服务器1")]
        self.session_seq = 1
        self.rt = self.sessions[0]
        self.tray_icon = None
        self.monitor_stop = threading.Event()
        self.events = queue.Queue()
        self.build_ui()
        self.load_session()
        self.rebuild_tabs()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Unmap>", self.on_unmap)
        self.after(120, self.poll)
        self.setup_tray()
        threading.Thread(target=self._monitor_loop, daemon=True).start()

    def build_ui(self):
        pad = {"padx": 0, "pady": 5}
        self.tabs = TabStrip(
            self, self.switch_session, self.close_session, self.add_session
        )
        self.tabs.pack(fill="x", padx=8, pady=(6, 0))

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=8, pady=(4, 0))

        # 右侧竖排操作按钮，一行一个
        side = ttk.LabelFrame(body, text="操作")
        side.pack(side="right", fill="y", padx=(8, 0), pady=5)
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)

        server = ttk.LabelFrame(left, text="服务器")
        server.pack(fill="x", **pad)
        self.var_host = tk.StringVar()
        self.var_port = tk.StringVar(value="22")
        self.var_user = tk.StringVar()
        self.var_pass = tk.StringVar()

        ttk.Label(server, text="IP / 主机").grid(row=0, column=0, sticky="e", padx=6, pady=4)
        ttk.Entry(server, textvariable=self.var_host, width=26).grid(row=0, column=1, sticky="w")
        ttk.Label(server, text="端口").grid(row=0, column=2, sticky="e", padx=6)
        ttk.Entry(server, textvariable=self.var_port, width=8).grid(row=0, column=3, sticky="w")
        ttk.Label(server, text="用户名").grid(row=1, column=0, sticky="e", padx=6, pady=4)
        ttk.Entry(server, textvariable=self.var_user, width=26).grid(row=1, column=1, sticky="w")
        ttk.Label(server, text="密码").grid(row=1, column=2, sticky="e", padx=6)
        ttk.Entry(server, textvariable=self.var_pass, width=18, show="*").grid(
            row=1, column=3, sticky="w"
        )

        mapping = ttk.LabelFrame(left, text="映射方式（服务器访问本机）")
        mapping.pack(fill="x", **pad)
        self.var_listen_ip = tk.StringVar()
        self.var_listen_port = tk.StringVar(value="7000")
        self.var_remote_port = tk.StringVar(value="7899")
        self.var_mode = tk.StringVar(value="direct")

        ttk.Radiobutton(
            mapping,
            text="直连映射（服务器可以访问本机）",
            variable=self.var_mode,
            value="direct",
            command=self.on_mode_change,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 0))
        ttk.Radiobutton(
            mapping,
            text="SSH 反向隧道（服务器无法访问本机）",
            variable=self.var_mode,
            value="tunnel",
            command=self.on_mode_change,
        ).grid(row=0, column=2, columnspan=2, sticky="w")

        self.var_remote_ip = tk.StringVar(value="127.0.0.1")

        self.lbl_listen_ip = ttk.Label(mapping, text="本机监听地址")
        self.lbl_listen_ip.grid(row=1, column=0, sticky="e", padx=6, pady=4)
        self.entry_listen_ip = ttk.Entry(mapping, textvariable=self.var_listen_ip, width=22)
        self.entry_listen_ip.grid(row=1, column=1, sticky="w")
        self.btn_auto_local = ttk.Button(
            mapping, text="自动识别", width=9, command=self.auto_local
        )
        self.btn_auto_local.grid(row=1, column=2, padx=6)
        self.lbl_listen_port = ttk.Label(mapping, text="本机监听端口")
        self.lbl_listen_port.grid(row=2, column=0, sticky="e", padx=6, pady=4)
        self.entry_listen_port = ttk.Entry(
            mapping, textvariable=self.var_listen_port, width=8
        )
        self.entry_listen_port.grid(row=2, column=1, sticky="w")
        self.btn_auto_listen_port = ttk.Button(
            mapping, text="自动分配", width=9, command=self.auto_listen_port
        )
        self.btn_auto_listen_port.grid(row=2, column=2, padx=6)

        self.lbl_remote_ip = ttk.Label(mapping, text="服务器监听地址")
        self.lbl_remote_ip.grid(row=1, column=0, sticky="e", padx=6, pady=4)
        self.entry_remote_ip = ttk.Entry(
            mapping, textvariable=self.var_remote_ip, width=22, state="readonly"
        )
        self.entry_remote_ip.grid(row=1, column=1, sticky="w")
        self.lbl_remote_port = ttk.Label(mapping, text="服务器监听端口")
        self.lbl_remote_port.grid(row=2, column=0, sticky="e", padx=6, pady=4)
        self.entry_remote_port = ttk.Entry(
            mapping, textvariable=self.var_remote_port, width=8
        )
        self.entry_remote_port.grid(row=2, column=1, sticky="w")
        self.btn_auto_remote_port = ttk.Button(
            mapping, text="自动分配", width=9, command=self.auto_remote_port
        )
        self.btn_auto_remote_port.grid(row=2, column=2, padx=6)

        self.btn_probe = ttk.Button(
            mapping, text="检测服务器是否支持", command=self.probe
        )
        self.btn_probe.grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))

        upstream = ttk.LabelFrame(left, text="上游代理（本机访问外网）")
        upstream.pack(fill="x", **pad)
        self.var_proxy_host = tk.StringVar()
        self.var_proxy_port = tk.StringVar(value="8080")

        ttk.Label(upstream, text="代理地址").grid(row=0, column=0, sticky="e", padx=6, pady=4)
        ttk.Entry(upstream, textvariable=self.var_proxy_host, width=30).grid(
            row=0, column=1, sticky="w"
        )
        ttk.Button(upstream, text="读取系统代理", width=12, command=self.auto_proxy).grid(
            row=0, column=2, padx=6
        )
        ttk.Label(upstream, text="端口").grid(row=1, column=0, sticky="e", padx=6, pady=(0, 6))
        ttk.Entry(upstream, textvariable=self.var_proxy_port, width=8).grid(
            row=1, column=1, sticky="w", pady=(0, 6)
        )

        test_url = ttk.Frame(left)
        test_url.pack(fill="x", pady=(0, 5))
        ttk.Label(test_url, text="测试地址").pack(side="left")
        self.var_test_url = tk.StringVar(value=TEST_URL)
        ttk.Entry(test_url, textvariable=self.var_test_url, width=40).pack(
            side="left", padx=6, fill="x", expand=True
        )

        self.btn_import = ttk.Button(side, text="导入配置", command=self.import_config)
        self.btn_export = ttk.Button(side, text="导出配置", command=self.export_config)
        self.btn_start = ttk.Button(side, text="启动代理", command=self.start)
        self.btn_test = ttk.Button(side, text="测试网络", command=self.test_only)
        self.btn_stop = ttk.Button(
            side, text="停止代理", command=self.stop_and_restore, state="disabled"
        )
        for btn in (
            self.btn_import,
            self.btn_export,
            self.btn_start,
            self.btn_test,
            self.btn_stop,
        ):
            btn.pack(fill="x", padx=8, pady=4)

        status_row = ttk.Frame(left)
        status_row.pack(fill="x")
        self.var_status = tk.StringVar(value="就绪")
        ttk.Label(status_row, textvariable=self.var_status, foreground="red").pack(
            side="left", padx=2
        )
        self.var_verbose = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            status_row, text="详细日志", variable=self.var_verbose
        ).pack(side="right")

        self.log_text = tk.Text(left, height=17, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True, pady=(4, 0))

    # ---------- 多服务器标签 ----------

    def field_vars(self):
        return {
            "host": self.var_host,
            "port": self.var_port,
            "user": self.var_user,
            "password": self.var_pass,
            "mode": self.var_mode,
            "listen_ip": self.var_listen_ip,
            "listen_port": self.var_listen_port,
            "remote_port": self.var_remote_port,
            "proxy_host": self.var_proxy_host,
            "proxy_port": self.var_proxy_port,
            "test_url": self.var_test_url,
        }

    def save_session(self):
        for key, var in self.field_vars().items():
            self.rt.data[key] = var.get()
        self.rt.status = self.var_status.get()

    def load_session(self):
        for key, var in self.field_vars().items():
            var.set(self.rt.data.get(key, ""))
        self.var_status.set(self.rt.status)
        self.on_mode_change()
        self.refresh_buttons()
        self.render_log()

    # ---------- 配置导入 / 导出 ----------

    def export_config(self):
        """把当前服务器的完整配置导出为 JSON。"""
        self.save_session()
        path = filedialog.asksaveasfilename(
            parent=self,
            title=f"导出 {self.rt.name} 的配置",
            defaultextension=".json",
            initialfile=f"{self.rt.name}.json",
            filetypes=[("配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(self.rt.data, fp, ensure_ascii=False, indent=2)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"导出失败：{exc}")
            return
        self.log(f"[配置] 已导出到 {path}（含密码，请妥善保管）\n")
        messagebox.showinfo(APP_TITLE, "配置已导出。")

    def import_config(self):
        """把导出的 JSON 读回当前服务器。"""
        if self.rt.busy:
            messagebox.showwarning(APP_TITLE, "当前操作尚未结束，请稍后再导入配置")
            return
        if self.rt.remote_configured or self.rt.forwarder or self.rt.tunnel_client:
            messagebox.showwarning(
                APP_TITLE, f"{self.rt.name} 正在运行，请先「停止代理」再导入配置"
            )
            return
        path = filedialog.askopenfilename(
            parent=self,
            title=f"导入 {self.rt.name} 的配置",
            filetypes=[("配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_TITLE, f"读取配置失败：{exc}")
            return
        if not isinstance(data, dict):
            messagebox.showerror(APP_TITLE, "配置文件格式不正确")
            return
        unknown = [key for key in data if key not in self.rt.data]
        for key in self.rt.data:
            if key in data:
                self.rt.data[key] = str(data[key])
        self.load_session()
        self.log(f"[配置] 已从 {path} 导入\n")
        if unknown:
            self.log(f"[配置] 已忽略未知字段：{', '.join(unknown)}\n")
        messagebox.showinfo(APP_TITLE, f"配置已导入到 {self.rt.name}。")

    def rebuild_tabs(self):
        self.tabs.set_tabs(
            [session.name for session in self.sessions],
            self.sessions.index(self.rt),
        )

    def select_tab(self, index):
        self.tabs.select(index)

    def add_session(self):
        if self.rt.busy:
            self.select_tab(self.sessions.index(self.rt))
            return
        if len(self.sessions) >= MAX_SESSIONS:
            messagebox.showwarning(
                APP_TITLE, f"最多同时管理 {MAX_SESSIONS} 个服务器，请先关闭不用的标签"
            )
            self.select_tab(self.sessions.index(self.rt))
            return
        self.save_session()
        self.session_seq += 1
        session = Session(f"服务器{self.session_seq}")
        self.sessions.append(session)
        self.rt = session
        self.load_session()
        self.rebuild_tabs()

    def close_session(self, index):
        session = self.sessions[index]
        if session is self.rt and session.busy:
            messagebox.showwarning(APP_TITLE, "当前操作尚未结束，请稍后再关闭")
            return
        active = session.remote_configured or session.forwarder or session.tunnel_client
        if active:
            answer = messagebox.askyesnocancel(
                APP_TITLE,
                f"关闭 {session.name}？映射和隧道会停止。\n是否先还原服务器配置？",
            )
            if answer is None:
                return
            if answer:
                cfg = self.session_conn_cfg(session)
                if cfg is None:
                    self._stop_session(session)
                else:
                    self.log(f"\n[关闭] 还原 {session.name} …\n")
                    self._restore_session(session, cfg, self.log)
            else:
                self._stop_session(session)
        session.closed = True
        was_current = session is self.rt
        self.sessions.remove(session)
        if not self.sessions:
            self.session_seq += 1
            self.sessions.append(Session(f"服务器{self.session_seq}"))
            self.rt = self.sessions[0]
            self.load_session()
        elif was_current:
            self.rt = self.sessions[min(index, len(self.sessions) - 1)]
            self.load_session()
        self.rebuild_tabs()

    def switch_session(self, index):
        if self.sessions[index] is self.rt:
            return
        if self.rt.busy:
            messagebox.showwarning(APP_TITLE, "当前操作尚未结束，请稍后再切换服务器")
            self.select_tab(self.sessions.index(self.rt))
            return
        self.save_session()
        self.rt = self.sessions[index]
        self.load_session()
        self.select_tab(index)

    def refresh_buttons(self):
        busy = bool(self.rt.busy)
        state = "disabled" if busy else "normal"
        self.btn_start.configure(state=state)
        self.btn_test.configure(state=state)
        self.btn_probe.configure(state=state)
        if not busy and (
            self.rt.remote_configured or self.rt.forwarder or self.rt.tunnel_client
        ):
            self.btn_stop.configure(state="normal")
        else:
            self.btn_stop.configure(state="disabled")

    @staticmethod
    def session_conn_cfg(session):
        data = session.data
        host = (data.get("host") or "").strip()
        if not host:
            return None
        try:
            port = int((data.get("port") or "22").strip())
        except ValueError:
            port = 22
        return {
            "host": host,
            "port": port,
            "user": (data.get("user") or "").strip(),
            "password": data.get("password") or "",
        }

    def any_active(self):
        return any(
            s.remote_configured or s.forwarder or s.tunnel_client for s in self.sessions
        )

    # ---------- 事件 ----------

    def log(self, text, session=None, verbose=False):
        """写入日志：默认归当前服务器，各服务器各留一份。

        verbose=True 的连接接入/断开记录，仅在勾选「详细日志」时输出。
        """
        session = self.rt if session is None else session
        if verbose and not self.var_verbose.get():
            return
        session.logs.append(text)
        if session is self.rt:
            self._append_log(text)

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def render_log(self):
        """切换服务器时，把日志框替换成该服务器自己的日志。"""
        text = "".join(self.rt.logs)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        if text:
            self.log_text.insert("end", text)
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def post(self, kind, payload=None):
        self.events.put((kind, payload))

    def poll(self):
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                if isinstance(payload, tuple):
                    session, text = payload[0], payload[1]
                    verbose = len(payload) > 2 and bool(payload[2])
                    self.log(text, session, verbose)
                else:
                    self.log(payload)
            elif kind == "done":
                self.on_done(*payload)
            elif kind == "test":
                self.on_test(*payload)
            elif kind == "probe":
                self.on_probe(*payload)
            elif kind == "probe_tunnel":
                self.on_probe_tunnel(*payload)
            elif kind == "fix":
                self.on_fix(*payload)
            elif kind == "auto_port":
                self.on_auto_port(*payload)
            elif kind == "cmd":
                if payload == "show":
                    self.restore_window()
                elif payload == "exit":
                    self.exit_app()
        self.after(120, self.poll)

    def auto_local(self):
        ip = self.var_host.get().strip()
        if not ip:
            messagebox.showwarning(APP_TITLE, "请先填写服务器 IP")
            return
        local = detect_local_ip(ip)
        if not local:
            messagebox.showwarning(APP_TITLE, "无法识别本机地址，请手动填写")
            return
        self.var_listen_ip.set(local)
        self.log(f"[本地] 识别到用于连接服务器的本机地址：{local}\n")

    def auto_proxy(self):
        found = detect_system_proxy()
        if not found:
            messagebox.showwarning(APP_TITLE, "未检测到系统代理，请手动填写")
            return
        self.var_proxy_host.set(found[0])
        self.var_proxy_port.set(str(found[1]))
        self.log(f"[本地] 检测到系统代理：{found[0]}:{found[1]}\n")

    def auto_listen_port(self):
        """在本机监听地址上找一个空闲端口填回输入框。"""
        ip = self.var_listen_ip.get().strip() or "0.0.0.0"
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((ip, 0))
            port = sock.getsockname()[1]
        except OSError as exc:
            messagebox.showwarning(APP_TITLE, f"自动分配失败：{exc}")
            return
        finally:
            sock.close()
        self.var_listen_port.set(str(port))
        self.log(f"[本地] 自动分配本机监听端口：{port}\n")

    def auto_remote_port(self):
        """让服务器 sshd 分配一个可用端口，成功后取消占用并填回输入框。"""
        if self.rt.worker and self.rt.worker.is_alive():
            return
        cfg, err = self.validate(need_forwarder=False)
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        self.set_running(True, "分配端口…")
        self.rt.worker = threading.Thread(
            target=self._auto_remote_port_flow, args=(cfg,), daemon=True
        )
        self.rt.worker.start()

    def _auto_remote_port_flow(self, cfg):
        rt = self.rt
        client = None
        try:
            self.post("log", (rt, "[分配] 连接服务器申请临时端口 …\n"))
            client = self.connect(cfg)
            transport = client.get_transport()
            port = transport.request_port_forward("127.0.0.1", 0)
            transport.cancel_port_forward("127.0.0.1", port)
            self.post("auto_port", (port, None))
        except paramiko.SSHException:
            self.post(
                "auto_port",
                (None, "服务器拒绝分配端口（AllowTcpForwarding 不是 yes）"),
            )
        except Exception as exc:
            self.post("auto_port", (None, f"分配失败：{exc}"))
        finally:
            if client:
                client.close()

    def on_auto_port(self, port, err):
        self.rt.worker = None
        if err:
            self.set_running(False, "分配失败")
            self.log(f"\n[分配] {err}\n")
            messagebox.showwarning(APP_TITLE, "自动分配失败，详情见日志。")
            return
        self.var_remote_port.set(str(port))
        self.set_running(False, "就绪")
        self.log(f"\n[分配] 服务器可用端口：{port}\n")

    def on_mode_change(self):
        direct = self.var_mode.get() == "direct"
        local_widgets = (
            self.lbl_listen_ip,
            self.entry_listen_ip,
            self.btn_auto_local,
            self.lbl_listen_port,
            self.entry_listen_port,
            self.btn_auto_listen_port,
        )
        remote_widgets = (
            self.lbl_remote_ip,
            self.entry_remote_ip,
            self.lbl_remote_port,
            self.entry_remote_port,
            self.btn_auto_remote_port,
        )
        for widget in (local_widgets if direct else remote_widgets):
            widget.grid()
        for widget in (remote_widgets if direct else local_widgets):
            widget.grid_remove()

    def validate(self, need_forwarder=True):
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        if not host:
            return None, "请填写服务器 IP"
        if not user:
            return None, "请填写用户名"
        if not self.var_pass.get():
            return None, "请填写密码"
        try:
            port = int(self.var_port.get().strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            return None, "SSH 端口必须是 1-65535 的整数"

        cfg = {
            "host": host,
            "port": port,
            "user": user,
            "password": self.var_pass.get(),
            "mode": self.var_mode.get(),
        }
        if not need_forwarder:
            return cfg, None

        proxy_host = self.var_proxy_host.get().strip()
        if not proxy_host:
            found = detect_system_proxy()
            if not found:
                return None, "未检测到系统代理，请手动填写上游代理"
            self.var_proxy_host.set(found[0])
            self.var_proxy_port.set(str(found[1]))
            proxy_host = found[0]
        try:
            proxy_port = int(self.var_proxy_port.get().strip())
            if not 1 <= proxy_port <= 65535:
                raise ValueError
        except ValueError:
            return None, "代理端口必须是 1-65535 的整数"

        test_url = self.var_test_url.get().strip() or TEST_URL
        if not test_url.startswith(("http://", "https://")):
            return None, "测试地址必须以 http:// 或 https:// 开头"
        cfg["test_url"] = test_url

        if cfg["mode"] == "tunnel":
            try:
                remote_port = int(self.var_remote_port.get().strip())
                if not 1 <= remote_port <= 65535:
                    raise ValueError
            except ValueError:
                return None, "服务器监听端口必须是 1-65535 的整数（可点「自动分配」）"
            listen_ip, listen_port = "127.0.0.1", remote_port
            cfg["remote_port"] = remote_port
        else:
            listen_ip = self.var_listen_ip.get().strip()
            if not listen_ip:
                listen_ip = detect_local_ip(host)
                if not listen_ip:
                    return None, "无法识别本机监听地址，请手动填写"
                self.var_listen_ip.set(listen_ip)
            try:
                listen_port = int(self.var_listen_port.get().strip())
                if not 1 <= listen_port <= 65535:
                    raise ValueError
            except ValueError:
                return None, "本机监听端口必须是 1-65535 的整数（可点「自动分配」）"

        cfg.update(
            {
                "listen_ip": listen_ip,
                "listen_port": listen_port,
                "proxy_host": proxy_host,
                "proxy_port": proxy_port,
            }
        )
        return cfg, None

    # ---------- 主流程 ----------

    def start(self):
        if self.rt.worker and self.rt.worker.is_alive():
            return
        cfg, err = self.validate()
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        self.log(f"\n========== {self.rt.name} ==========\n")
        self.set_running(True, "配置中…")
        self.rt.worker = threading.Thread(
            target=self._start_flow, args=(cfg,), daemon=True
        )
        self.rt.worker.start()

    def _start_flow(self, cfg):
        rt = self.rt
        # 重新启动前清理上一次的映射/隧道，避免端口被自己占用
        rt.want_tunnel = False
        rt.tunnel_cfg = None
        if rt.tunnel_client is not None:
            self.post("log", (rt, "[隧道] 关闭上一次的隧道连接\n"))
            self._close_tunnel(rt)
        if rt.forwarder:
            rt.forwarder.stop()
            rt.forwarder = None
        rt.remote_configured = False
        rt.active = None

        if cfg["mode"] == "direct":
            try:
                rt.forwarder = Forwarder(
                    cfg["listen_ip"],
                    cfg["listen_port"],
                    cfg["proxy_host"],
                    cfg["proxy_port"],
                    lambda t: self.post("log", (rt, t)),
                    lambda t: self.post("log", (rt, t, True)),
                )
                rt.forwarder.start()
                cfg["listen_ip"] = rt.forwarder.listen_ip
                cfg["listen_port"] = rt.forwarder.listen_port
            except RuntimeError as exc:
                rt.forwarder = None
                self.post("done", (False, str(exc) + "\n请检查端口是否被占用。"))
                return

        client = None
        keep_client = False
        try:
            client = self.connect(cfg)
            if cfg["mode"] == "tunnel":
                self.open_tunnel(rt, client, cfg)
            ok, msg = self.apply_remote(rt, client, cfg)
            # 只要远端配置已写入，就保留隧道，便于直接重试「测试网络」
            keep_client = cfg["mode"] == "tunnel" and rt.remote_configured
            if not ok:
                self.post("done", (False, msg))
                return
            rt.active = (cfg["listen_ip"], cfg["listen_port"])
            if cfg["mode"] == "tunnel":
                rt.want_tunnel = True
                rt.tunnel_cfg = dict(cfg)
            self.post("done", (True, "配置完成，可在服务器新终端中直接访问外网。"))
        except paramiko.AuthenticationException:
            self.post("done", (False, "用户名或密码错误（也可能服务器禁用了密码登录）"))
        except paramiko.SSHException as exc:
            self.post("done", (False, f"SSH 协议错误：{exc}"))
        except OSError as exc:
            self.post("done", (False, f"网络错误：{exc}"))
        finally:
            if not keep_client:
                if client is not None and rt.tunnel_client is client:
                    self._close_tunnel(rt)
                elif client is not None:
                    client.close()
            if not rt.remote_configured:
                rt.active = None
                if rt.forwarder:
                    rt.forwarder.stop()
                    rt.forwarder = None

    def open_tunnel(self, session, client, cfg):
        transport = client.get_transport()
        target = (cfg["proxy_host"], cfg["proxy_port"])
        log = lambda t: self.post("log", (session, t))  # noqa: E731

        # 注意：Paramiko 在 SSH 传输线程内同步调用该回调，
        # 回调里不能做任何阻塞操作（否则数据通道整体停摆），必须另起线程。
        def handler(chan, origin, server):
            threading.Thread(
                target=self._relay,
                args=(chan, target, origin, session),
                daemon=True,
            ).start()

        requested = cfg["remote_port"]
        port = transport.request_port_forward("127.0.0.1", requested, handler)
        session.tunnel_client = client
        session.tunnel_port = port
        cfg["listen_ip"] = "127.0.0.1"
        cfg["listen_port"] = port
        cfg["remote_port"] = port
        auto = "（自动分配）" if not requested else ""
        log(
            f"[隧道] 服务器 127.0.0.1:{port}{auto} "
            f"-> 本机 {target[0]}:{target[1]}\n"
        )

    def _relay(self, chan, target, origin, session):
        log = lambda t: self.post("log", (session, t))  # noqa: E731
        vlog = lambda t: self.post("log", (session, t, True))  # noqa: E731
        try:
            upstream = socket.create_connection(target, timeout=10)
        except OSError as exc:
            log(f"[隧道] 连接上游 {target[0]}:{target[1]} 失败：{exc}\n")
            chan.close()
            return
        vlog(f"[隧道] {origin[0]} 接入 -> {target[0]}:{target[1]}\n")
        t1 = threading.Thread(
            target=self._chan_to_sock, args=(chan, upstream), daemon=True
        )
        t2 = threading.Thread(
            target=self._sock_to_chan, args=(upstream, chan), daemon=True
        )
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        vlog(f"[隧道] {origin[0]} 断开\n")
    @staticmethod
    def _chan_to_sock(chan, sock):
        try:
            while True:
                data = chan.recv(65536)
                if not data:
                    break
                sock.sendall(data)
        except Exception:
            pass
        finally:
            for item in (chan, sock):
                try:
                    item.close()
                except Exception:
                    pass

    @staticmethod
    def _sock_to_chan(sock, chan):
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chan.sendall(data)
        except Exception:
            pass
        finally:
            for item in (chan, sock):
                try:
                    item.close()
                except Exception:
                    pass

    def _close_tunnel(self, session):
        """取消远端端口转发并关闭隧道连接。"""
        client = session.tunnel_client
        port = session.tunnel_port
        session.tunnel_client = None
        session.tunnel_port = None
        if client is None:
            return
        try:
            if port:
                client.get_transport().cancel_port_forward("127.0.0.1", port)
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    def connect(self, cfg, session=None):
        session = self.rt if session is None else session
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.post(
            "log",
            (session, f"[SSH] 连接 {cfg['user']}@{cfg['host']}:{cfg['port']} …\n"),
        )
        client.connect(
            hostname=cfg["host"],
            port=cfg["port"],
            username=cfg["user"],
            password=cfg["password"],
            timeout=CONNECT_TIMEOUT,
            banner_timeout=CONNECT_TIMEOUT,
            auth_timeout=CONNECT_TIMEOUT,
            look_for_keys=False,
            allow_agent=False,
        )
        self.post("log", (session, "[SSH] 连接成功\n"))
        # 定期发 SSH 保活包：既能让中间设备（NAT/防火墙）保留会话，
        # 也能尽快发现已经断掉的连接，避免长连接被静默掐断
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(30)
        return client

    def apply_remote(self, session, client, cfg):
        listen = f"{cfg['listen_ip']}:{cfg['listen_port']}"
        check = (
            f"timeout 4 bash -c '</dev/tcp/{cfg['listen_ip']}/{cfg['listen_port']}' "
            "&& echo REACHABLE || echo UNREACHABLE"
        )
        rc, out, err = run_remote_bash(client, check, timeout=15)
        self.post(
            "log",
            (session, f"[检查] 服务器访问本机映射 {listen}：{out.strip() or err.strip()}\n"),
        )
        reachable = "UNREACHABLE" not in out and "REACHABLE" in out
        if not reachable:
            if cfg["mode"] == "tunnel":
                return False, (
                    f"服务器无法通过隧道访问 {listen}。\n"
                    "请检查：\n"
                    "1. 服务器 sshd 是否允许 TCP 转发（AllowTcpForwarding）；\n"
                    "2. 远端端口是否被占用（可换一个端口重试）。"
                )
            return False, (
                f"服务器无法连接 {listen}。\n"
                "请检查：\n"
                "1. 本机防火墙/杀毒软件是否放行该端口入站；\n"
                "2. 监听地址是否选错（可用「自动识别」）；\n"
                "3. 服务器与本机网络是否互通（若本机无公网可达地址，"
                "请改用「SSH 反向隧道」模式）。"
            )

        no_proxy = "localhost,127.0.0.1,::1"
        rc, out, err = run_remote_bash(
            client, remote_script("install", cfg["listen_ip"], cfg["listen_port"], no_proxy)
        )
        self.post("log", (session, out + err))
        if rc != 0:
            return False, f"写入 ~/.bashrc 失败（退出码 {rc}）"

        session.remote_configured = True
        url = cfg.get("test_url", TEST_URL)
        self.post("log", (session, f"\n[测试] 通过代理访问 {url} …\n"))
        code, err_text = self.curl_test(client, cfg, url)
        if code == "200":
            self.post("log", (session, f"[测试] {url} 返回 200，代理可用\n"))
            return True, "配置完成"
        if "certificate" in err_text.lower() or "ssl" in err_text.lower():
            self.post("log", (session, f"[测试] 证书错误：{err_text.strip()}\n"))
            self.post(
                "log",
                (session, "[提示] 服务器缺少企业根证书，请先用 CA 工具（CorpCAInstaller / "
                 "corp-ca-setup.sh）更新证书后重试。\n"),
            )
            return True, (
                "代理已配置，但服务器访问外网时证书校验失败。\n"
                "请先用 CA 证书工具更新服务器根证书，再点「测试网络」重试。"
            )
        self.post("log", (session, f"[测试] 访问失败：{err_text.strip()}\n"))
        return False, "代理已写入，但访问外网失败，请查看日志"

    @staticmethod
    def curl_test(client, cfg, url):
        proxy = f"http://{cfg['listen_ip']}:{cfg['listen_port']}"
        cmd = (
            f"http_proxy={shlex.quote(proxy)} https_proxy={shlex.quote(proxy)} "
            "no_proxy=localhost,127.0.0.1 curl -sS -o /dev/null -w '%{http_code}' "
            f"--max-time 25 {shlex.quote(url)}"
        )
        rc, out, err = run_remote_bash(client, cmd, timeout=45)
        code = out.strip()
        if rc != 0:
            return "000", err or out
        return code, err

    def test_only(self):
        if self.rt.worker and self.rt.worker.is_alive():
            return
        cfg, err = self.validate()
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        if cfg["mode"] == "tunnel":
            want = cfg["remote_port"]
            if not self.rt.tunnel_client or (want and self.rt.tunnel_port != want):
                messagebox.showwarning(
                    APP_TITLE, "隧道尚未建立（或端口已变更），请先点「启动代理」"
                )
                return
        elif not self.rt.forwarder:
            messagebox.showwarning(APP_TITLE, "本机映射未启动，请先点「启动代理」")
            return
        self.set_running(True, "测试中…")
        self.rt.worker = threading.Thread(
            target=self._test_flow, args=(cfg,), daemon=True
        )
        self.rt.worker.start()

    def _test_flow(self, cfg):
        rt = self.rt
        cfg = dict(cfg)
        if cfg["mode"] == "tunnel" and rt.tunnel_port:
            cfg["listen_ip"], cfg["listen_port"] = "127.0.0.1", rt.tunnel_port
        elif cfg["mode"] == "direct" and rt.forwarder:
            cfg["listen_ip"] = rt.forwarder.listen_ip
            cfg["listen_port"] = rt.forwarder.listen_port
        reuse = rt.tunnel_client if cfg["mode"] == "tunnel" else None
        client = None
        try:
            client = reuse or self.connect(cfg)
            url = cfg.get("test_url", TEST_URL)
            self.post("log", f"\n[测试] 通过代理访问 {url} …\n")
            code, err_text = self.curl_test(client, cfg, url)
            if code == "200":
                self.post("test", (True, f"服务器访问 {url} 成功（HTTP 200）"))
            elif "certificate" in err_text.lower() or "ssl" in err_text.lower():
                self.post(
                    "test",
                    (False, "证书校验失败，请用 CA 工具更新服务器根证书后重试"),
                )
            else:
                self.post("test", (False, f"访问失败：{err_text.strip()[:200]}\n查看日志"))
        except Exception as exc:
            self.post("test", (False, f"测试出错：{exc}"))
        finally:
            if client and client is not reuse:
                client.close()

    # ---------- 支持性检测 ----------

    def probe(self):
        if self.rt.worker and self.rt.worker.is_alive():
            return
        cfg, err = self.validate(need_forwarder=False)
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        self.rt.probe_cfg = cfg

        if cfg["mode"] == "tunnel":
            try:
                port = int(self.var_remote_port.get().strip())
                if not 1 <= port <= 65535:
                    raise ValueError
            except ValueError:
                messagebox.showwarning(
                    APP_TITLE, "服务器监听端口必须是 1-65535 的整数（可点「自动分配」）"
                )
                return
            cfg["remote_port"] = port
            cfg["probe_ip"] = "127.0.0.1"
            self.set_running(True, "检测中…")
            self.rt.worker = threading.Thread(
                target=self._probe_tunnel_flow, args=(cfg,), daemon=True
            )
            self.rt.worker.start()
            return

        ip = self.var_listen_ip.get().strip() or detect_local_ip(cfg["host"])
        if not ip:
            messagebox.showwarning(
                APP_TITLE, "无法识别本机地址，请先填写本机监听地址"
            )
            return
        try:
            port = int(self.var_listen_port.get().strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showwarning(
                APP_TITLE, "本机监听端口必须是 1-65535 的整数（可点「自动分配」）"
            )
            return
        self.var_listen_ip.set(ip)
        cfg["probe_ip"] = ip
        cfg["probe_port"] = port
        self.set_running(True, "检测中…")
        self.rt.worker = threading.Thread(
            target=self._probe_flow, args=(cfg,), daemon=True
        )
        self.rt.worker.start()

    def _probe_flow(self, cfg):
        rt = self.rt
        ip, port = cfg["probe_ip"], cfg["probe_port"]
        client = None
        temp = None
        try:
            self.post("log", f"\n[检测] 临时监听 {ip}:{port}，测试服务器能否连入 …\n")
            reuse = (
                rt.forwarder
                and rt.forwarder.listen_ip == ip
                and rt.forwarder.listen_port == port
            )
            if reuse:
                self.post("log", f"[检测] 复用现有映射 {ip}:{port}\n")
            else:
                temp = TempListener(ip, port)
                temp.start()
            client = self.connect(cfg)
            check = (
                f"timeout 4 bash -c '</dev/tcp/{ip}/{port}' "
                "&& echo REACHABLE || echo UNREACHABLE"
            )
            _, out, err = run_remote_bash(client, check, timeout=15)
            reachable = "UNREACHABLE" not in out and "REACHABLE" in out
            self.post(
                "log",
                f"[检测] 服务器访问 {ip}:{port}：{out.strip() or err.strip()}\n",
            )
            if reachable:
                msg = (
                    f"服务器可以访问本机 {ip}:{port}。\n\n"
                    "支持「直连映射」：路径更短，通常更快；\n"
                    "「SSH 反向隧道」更稳妥，两种都可以使用。"
                )
            else:
                msg = (
                    f"服务器无法访问本机 {ip}:{port}。\n\n"
                    "不支持「直连映射」，只能使用「SSH 反向隧道」（无需本机入站可达）。"
                )
            self.post("probe", (reachable, msg))
        except OSError as exc:
            self.post("probe", (False, f"本机无法监听 {ip}:{port}：{exc}"))
        except Exception as exc:
            self.post("probe", (False, f"检测失败：{exc}"))
        finally:
            if temp:
                temp.stop()
            if client:
                client.close()

    def _probe_tunnel_flow(self, cfg):
        rt = self.rt
        client = None
        ip = cfg.get("probe_ip", "127.0.0.1")
        port = cfg.get("remote_port", 0)
        try:
            # 隧道已在本机运行时，直接用它作为"支持"的证据
            live = rt.tunnel_client
            transport = live.get_transport() if live else None
            if (
                transport is not None
                and transport.is_active()
                and (port == 0 or port == rt.tunnel_port)
            ):
                self.post(
                    "log",
                    f"[检测] 隧道已在 127.0.0.1:{rt.tunnel_port} 运行，无需重复检测\n",
                )
                self.post("probe_tunnel", (True, f"隧道已在 127.0.0.1:{rt.tunnel_port} 运行"))
                return
            target = f"{ip}:{port}" if port else f"{ip}:自动分配"
            self.post("log", f"\n[检测] 检查服务器是否允许在 {target} 建立反向转发 …\n")
            client = self.connect(cfg)
            ok, detail = self._tunnel_capable(client, ip, port)
            if not ok:
                detail = self._explain_tunnel_failure(client, ip, port)
            self.post("log", f"[检测] {detail}\n")
            self.post("probe_tunnel", (ok, detail))
        except Exception as exc:
            self.post("probe_tunnel", (None, f"检测失败：{exc}"))
        finally:
            if client:
                client.close()

    def _explain_tunnel_failure(self, client, ip, port):
        """SSH 协议只返回"成功/失败"，需再探测一次才能区分具体原因。"""
        transport = client.get_transport()
        if transport is None or not transport.is_active():
            return "SSH 连接已断开，无法判断失败原因"
        # 换一个由服务器临时分配的端口：仍然失败说明是权限问题
        ok, _ = self._tunnel_capable(client, ip, 0)
        if not ok:
            return "服务器不允许反向转发（AllowTcpForwarding 不是 yes）"
        # 权限没问题，再查该端口是否已被监听
        if self._port_in_use(client, port):
            return f"服务器 {ip}:{port} 已被占用，请换端口或点「自动分配」"
        return (
            f"服务器拒绝在 {ip}:{port} 建立转发"
            "（可能受 PermitListen 限制，或端口刚被其他进程占用）"
        )

    @staticmethod
    def _port_in_use(client, port):
        """在服务器上检查指定端口是否已有进程监听。"""
        cmd = (
            "(ss -lnt 2>/dev/null || netstat -lnt 2>/dev/null) "
            f"| awk '{{print $4}}' | grep -Eq '[:.]{port}$' && echo BUSY || echo FREE"
        )
        try:
            _, out, _ = run_remote_bash(client, cmd, timeout=15)
        except Exception:
            return False
        return "BUSY" in out

    @staticmethod
    def _tunnel_capable(client, ip="127.0.0.1", port=0):
        """按配置的地址/端口请求一次转发，成功后立即取消。"""
        transport = client.get_transport()
        if transport is None or not transport.is_active():
            return False, "SSH 连接已失效"
        try:
            assigned = transport.request_port_forward(ip, port)
        except paramiko.SSHException:
            if port:
                return False, (
                    f"服务器拒绝在 {ip}:{port} 建立反向转发"
                    "（AllowTcpForwarding 不是 yes，或该端口已被占用）"
                )
            return False, "服务器拒绝了反向转发请求（AllowTcpForwarding 不是 yes）"
        transport.cancel_port_forward(ip, assigned)
        if port:
            return True, f"服务器允许在 {ip}:{port} 建立反向转发"
        return True, f"服务器允许反向转发（临时分配端口 {assigned}）"

    def on_probe(self, ok, msg):
        self.set_running(False, "可达" if ok else "不可达")
        self.log(f"\n[检测] {msg}\n")
        if ok:
            messagebox.showinfo(APP_TITLE, "支持直连映射。")
        else:
            messagebox.showwarning(APP_TITLE, "不支持直连映射，只能使用 SSH 反向隧道。")

    def on_probe_tunnel(self, ok, detail):
        self.rt.worker = None  # 检测线程已结束，避免阻断后续修复
        if ok is None:
            self.set_running(False, "检测失败")
            self.log(f"\n[检测] {detail}\n")
            messagebox.showwarning(APP_TITLE, "检测失败，详情见日志。")
            return
        if ok:
            self.set_running(False, "支持")
            self.log(f"\n[检测] {detail}\n")
            messagebox.showinfo(APP_TITLE, "支持「SSH 反向隧道」。")
            return
        self.set_running(False, "不支持")
        self.log(f"\n[检测] {detail}\n")
        ask = messagebox.askyesno(
            APP_TITLE,
            "服务器不支持「SSH 反向隧道」。\n"
            "是否尝试自动修改服务器 sshd 配置？\n"
            "需要该账号具有 root 或 sudo 权限。",
        )
        if ask:
            self.fix_forwarding()

    def fix_forwarding(self):
        if self.rt.worker and self.rt.worker.is_alive():
            return
        if not self.rt.probe_cfg:
            messagebox.showwarning(APP_TITLE, "请先执行一次检测")
            return
        self.set_running(True, "修复中…")
        self.rt.worker = threading.Thread(
            target=self._fix_forwarding_flow, args=(self.rt.probe_cfg,), daemon=True
        )
        self.rt.worker.start()

    def _fix_forwarding_flow(self, cfg):
        client = None
        try:
            self.post("log", "\n[修复] 登录服务器修改 sshd 配置 …\n")
            client = self.connect(cfg)
            rc, out, err = self._run_fix_script(client, cfg)
            text = (out or "").strip()
            if text:
                self.post("log", text + "\n")
            if rc != 0:
                if rc == 5:
                    detail = "该账号没有 root/sudo 权限，无法自动修改 sshd 配置。"
                else:
                    reason = (
                        text.splitlines()[-1]
                        if text
                        else (err.strip()[:200] or "未知原因")
                    )
                    detail = f"自动修复失败：{reason}"
                self.post("fix", (False, detail))
                return
            # sshd 重载只影响新连接，必须新建连接才能验证
            client.close()
            client = None
            self.post("log", "[修复] 新建 SSH 连接复测反向转发 …\n")
            client = self.connect(cfg)
            ip = cfg.get("probe_ip", "127.0.0.1")
            port = cfg.get("remote_port", 0)
            ok, detail = self._tunnel_capable(client, ip, port)
            if ok:
                self.post("fix", (True, detail))
            else:
                detail = self._explain_tunnel_failure(client, ip, port)
                self.post(
                    "fix",
                    (False, f"{detail}\n配置已写入并重载，但仍不可用。"),
                )
        except Exception as exc:
            self.post("fix", (False, f"修复出错：{exc}"))
        finally:
            if client:
                client.close()

    def on_fix(self, ok, detail):
        self.set_running(False, "支持" if ok else "仍不支持")
        self.log(f"\n[修复] {detail}\n")
        if ok:
            messagebox.showinfo(
                APP_TITLE, "已开启 AllowTcpForwarding，可以点「启动代理」。"
            )
        else:
            messagebox.showwarning(
                APP_TITLE, "自动修改失败，请联系管理员配置 AllowTcpForwarding yes。"
            )

    def _run_fix_script(self, client, cfg):
        args = shlex.quote(cfg["user"])
        rc, out, _ = run_remote_bash(client, "id -u", timeout=15)
        if rc == 0 and out.strip() == "0":
            self.post("log", "[修复] 当前为 root，直接修改\n")
            return run_remote_bash(client, SSHD_FIX_SCRIPT, timeout=90, args=args)
        self.post("log", "[修复] 使用 sudo 提权修改\n")
        rc, out, err = run_remote_sudo_bash(
            client, SSHD_FIX_SCRIPT, cfg["password"], timeout=90, args=args
        )
        if rc == 126:
            return (
                5,
                "[修复] 无法通过 sudo 执行（密码不正确，或 sudo 策略未放行 bash）。\n"
                f"[修复] {err}\n"
                "[修复] 请联系管理员以 root 执行（只对当前用户生效）：\n"
                f"  1) 在 /etc/ssh/sshd_config 末尾追加：\n"
                f"         Match User {cfg['user']}\n"
                f"             AllowTcpForwarding yes\n"
                f"  2) 校验：sshd -T -C user={cfg['user']} | grep -i allowtcpforwarding 应为 yes；\n"
                "  3) 重载：systemctl reload sshd",
                "",
            )
        return rc, out, err

    def stop_and_restore(self):
        if self.rt.worker and self.rt.worker.is_alive():
            return
        cfg, err = self.validate(need_forwarder=False)
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        self.rt.want_tunnel = False
        self.set_running(True, "还原中…")
        self.rt.worker = threading.Thread(
            target=self._restore_flow, args=(cfg,), daemon=True
        )
        self.rt.worker.start()

    def _restore_flow(self, cfg):
        rt = self.rt
        self._restore_session(rt, cfg, lambda t: self.post("log", (rt, t)))
        self.post("done", (True, "已停止映射并还原服务器配置"))

    def _restore_session(self, session, cfg, log):
        """同步还原一个服务器的映射与远端配置，退出程序时也复用。"""
        session.want_tunnel = False
        client = None
        try:
            if session.remote_configured:
                client = self.connect(cfg)
                rc, out, err = run_remote_bash(client, remote_script("uninstall"))
                log(out + err)
                if rc == 0:
                    session.remote_configured = False
                    log("[还原] 服务器 ~/.bashrc 中的代理配置已移除\n")
                else:
                    log(f"[还原] 远端返回 {rc}\n")
        except Exception as exc:
            log(f"[还原] 失败：{exc}\n")
        finally:
            session.tunnel_cfg = None
            if client:
                client.close()
            if session.tunnel_client is not None:
                self._close_tunnel(session)
                log("[隧道] 已关闭 SSH 反向隧道\n")
            if session.forwarder:
                session.forwarder.stop()
                session.forwarder = None
            session.active = None

    # ---------- 状态 ----------

    def on_done(self, ok, msg):
        self.set_running(False, "完成" if ok else "失败")
        self.log(f"\n{'[完成]' if ok else '[失败]'} {msg}\n")
        if ok:
            messagebox.showinfo(APP_TITLE, msg)
        else:
            first = msg.strip().splitlines()[0] if msg.strip() else "未知错误"
            messagebox.showerror(APP_TITLE, f"操作失败：{first}")

    def on_test(self, ok, msg):
        self.set_running(False, "测试完成" if ok else "测试失败")
        self.log(f"\n[测试] {msg}\n")
        if ok:
            messagebox.showinfo(APP_TITLE, "测试成功，代理可用。")
        else:
            messagebox.showwarning(APP_TITLE, "测试失败，详情见日志。")

    def set_running(self, running, status):
        self.rt.busy = running
        self.refresh_buttons()
        self.var_status.set(status)

    def clear_log(self):
        self.rt.logs.clear()
        self.render_log()

    # ---------- 托盘 / 自动重连 ----------

    def setup_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            self.log("[提示] 未安装 pystray / Pillow，托盘功能不可用\n")
            return
        try:
            image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            draw.ellipse((2, 2, 62, 62), fill=(28, 110, 200, 255))
            draw.rectangle((14, 28, 38, 36), fill="white")
            draw.polygon([(38, 18), (52, 32), (38, 46)], fill="white")
            menu = pystray.Menu(
                pystray.MenuItem("显示窗口", lambda *_: self.post("cmd", "show"), default=True),
                pystray.MenuItem("退出", lambda *_: self.post("cmd", "exit")),
            )
            self.tray_icon = pystray.Icon("ServerProxyTool", image, APP_TITLE, menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
            self.log("[托盘] 已启用：关闭窗口会最小化到托盘，右键托盘图标可退出\n")
        except Exception as exc:
            self.tray_icon = None
            self.log(f"[托盘] 启用失败：{exc}\n")

    def on_unmap(self, event):
        if self.tray_icon is not None and self.state() == "iconic":
            self.withdraw()

    def restore_window(self):
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def hide_to_tray(self):
        self.withdraw()
        if self.tray_icon is not None:
            try:
                self.tray_icon.notify("仍在后台运行，右键托盘图标可退出", APP_TITLE)
            except Exception:
                pass

    def _monitor_loop(self):
        """定时检查所有服务器的隧道，断开后自动重建（远端 ~/.bashrc 不需要重写）。"""
        fails = {}
        while not self.monitor_stop.wait(4):
            for session in list(self.sessions):
                if session.closed:
                    continue
                if not session.want_tunnel or not session.tunnel_cfg:
                    fails.pop(session.name, None)
                    continue
                client = session.tunnel_client
                transport = client.get_transport() if client else None
                if transport is not None and transport.is_active():
                    fails[session.name] = 0
                    continue
                cfg = session.tunnel_cfg
                self.post("log", (session, "\n[隧道] 连接已断开，正在重连 …\n"))
                self._close_tunnel(session)
                try:
                    self.open_tunnel(session, self.connect(cfg, session), cfg)
                    fails[session.name] = 0
                    self.post(
                        "log", (session, "[隧道] 已恢复，服务器代理继续可用\n")
                    )
                except Exception as exc:
                    count = fails.get(session.name, 0) + 1
                    fails[session.name] = count
                    if count == 1 or count % 15 == 0:
                        self.post(
                            "log",
                            (session, f"[隧道] 第 {count} 次重连失败：{exc}"
                             "（每 4 秒持续重试）\n"),
                        )

    def on_close(self):
        if self.tray_icon is not None:
            self.hide_to_tray()
            return
        self.exit_app()

    def exit_app(self):
        self.save_session()
        active = [
            s
            for s in self.sessions
            if s.remote_configured or s.forwarder or s.tunnel_client
        ]
        if not active:
            self._shutdown()
            return
        answer = messagebox.askyesnocancel(
            APP_TITLE,
            "退出后映射将停止。是否先还原服务器配置？",
        )
        if answer is None:
            return
        if answer:
            for session in active:
                cfg = self.session_conn_cfg(session)
                if cfg is None:
                    self.log(f"\n[退出] {session.name} 缺少服务器地址，跳过还原\n")
                    self._stop_session(session)
                    continue
                self.log(f"\n[退出] 还原 {session.name} …\n")
                self._restore_session(session, cfg, self.log)
        else:
            for session in active:
                self._stop_session(session)
        self._shutdown()

    def _stop_session(self, session):
        """只断开映射/隧道，不改远端配置。"""
        session.want_tunnel = False
        session.tunnel_cfg = None
        if session.tunnel_client is not None:
            self._close_tunnel(session)
        if session.forwarder:
            session.forwarder.stop()
            session.forwarder = None
        session.active = None

    def _shutdown(self):
        self.monitor_stop.set()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
