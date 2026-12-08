# -*- coding: utf-8 -*-
"""企业根证书远程安装工具（Windows GUI）

通过 SSH/SFTP 把本地证书和 corp-ca-setup.sh 上传到 Linux 服务器，
在远端执行与命令行版完全一致的安装逻辑，并实时回显输出。
密码仅保存在内存中，不写入磁盘。
"""

import io
import os
import queue
import shlex
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

import paramiko

APP_TITLE = "企业根证书远程安装工具"
CONNECT_TIMEOUT = 15
LOG_END = "\n"


def resource_path(name):
    """PyInstaller 打包后从临时解包目录取资源；源码运行时先找本目录再找上级目录"""
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)), name)
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    for folder in (here, parent, os.path.join(parent, "linux")):
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(here, name)


def exe_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def find_local_cert():
    """exe 同目录下只有一个 .pem/.crt 时作为默认证书"""
    base = exe_dir()
    certs = []
    for name in os.listdir(base):
        if name.lower().endswith((".pem", ".crt")):
            certs.append(os.path.join(base, name))
    return certs[0] if len(certs) == 1 else ""


class RemoteInstaller(threading.Thread):
    """后台线程：连接、上传、执行、清理"""

    def __init__(self, cfg, post):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.post = post
        self.cancel = threading.Event()
        self.client = None
        self.remote_dir = None

    # ---------- 内部工具 ----------

    def log(self, text):
        if text:
            self.post("log", text)

    def exec_simple(self, cmd, stdin_data=None, timeout=120):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        if stdin_data is not None:
            stdin.write(stdin_data)
            stdin.flush()
        # 没有输入时也要给 EOF，避免远端命令或 shell 配置读 stdin 时一直等
        stdin.channel.shutdown_write()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def stream_exec(self, cmd, stdin_data=None, capture=False):
        """执行并实时回显合并后的 stdout/stderr，返回退出码

        capture=True 时返回 (退出码, 完整输出)，用于识别 sudo 拒绝执行。
        """
        chan = self.client.get_transport().open_session()
        chan.set_combine_stderr(True)
        chan.exec_command(cmd)
        if stdin_data is not None:
            # 用于 sudo -S 从 stdin 读取密码
            chan.sendall(stdin_data.encode("utf-8"))
        # 没有输入时也要给 EOF，避免命令读 stdin 时一直等
        chan.shutdown_write()
        buf = [] if capture else None
        while True:
            if self.cancel.is_set():
                chan.close()
                raise RuntimeError("用户已取消")
            if chan.recv_ready():
                data = chan.recv(4096).decode("utf-8", "replace")
                if buf is not None:
                    buf.append(data)
                self.log(data)
                continue
            if chan.exit_status_ready() and not chan.recv_ready():
                break
            time.sleep(0.05)
        code = chan.recv_exit_status()
        if buf is not None:
            return code, "".join(buf)
        return code

    # ---------- 主流程 ----------

    def run(self):
        ok = False
        try:
            self.connect()
            self.upload()
            self.install()
            ok = True
        except paramiko.AuthenticationException:
            self.log("\n[错误] 用户名或密码错误（也可能是服务器禁用了密码登录）\n")
        except paramiko.SSHException as exc:
            self.log(f"\n[错误] SSH 协议错误：{exc}\n")
        except (OSError, RuntimeError) as exc:
            self.log(f"\n[错误] {exc}\n")
        except Exception as exc:  # 兜底，避免线程静默退出
            self.log(f"\n[错误] 未预期异常：{exc}\n")
        finally:
            self.cleanup()
            self.post("done", "1" if ok else "0")

    def connect(self):
        cfg = self.cfg
        self.log(f"[连接] {cfg['user']}@{cfg['host']}:{cfg['port']} ...\n")
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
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
        self.client = client
        self.log("[连接] 成功\n")

    def upload(self):
        cfg = self.cfg
        sftp = self.client.open_sftp()
        self.remote_dir = f"/tmp/corp-ca-gui-{int(time.time())}"
        sftp.mkdir(self.remote_dir)

        # 安装才需要证书；卸载只上传脚本
        if cfg.get("action", "install") == "install":
            remote_cert = f"{self.remote_dir}/corp-ca.pem"
            sftp.put(cfg["cert"], remote_cert)
            self.log(f"[上传] 证书 -> {remote_cert}\n")

        # 脚本统一转成 LF，避免 Windows 换行导致远端 /usr/bin/env 报错
        with open(resource_path("corp-ca-setup.sh"), "rb") as fh:
            script_bytes = fh.read().replace(b"\r\n", b"\n")
        remote_script = f"{self.remote_dir}/corp-ca-setup.sh"
        sftp.putfo(io.BytesIO(script_bytes), remote_script)
        sftp.chmod(remote_script, 0o755)
        sftp.close()

        self.log(f"[上传] 脚本 -> {remote_script}\n")

    def install(self):
        cfg = self.cfg
        rc, out, err = self.exec_simple("id -u")
        if rc != 0:
            raise RuntimeError(f"无法获取远端用户权限：{err.strip()}")
        is_root = out.strip() == "0"

        script = f"{self.remote_dir}/corp-ca-setup.sh"
        action = cfg.get("action", "install")
        verb = "卸载" if action == "uninstall" else "安装"
        user_opt = ""

        if action == "uninstall":
            base_args = "--uninstall"
        else:
            base_args = f"{self.remote_dir}/corp-ca.pem"
            if cfg["dry_run"]:
                base_args += " --dry-run"
            if cfg["java"]:
                base_args += " --java"
            test_url = cfg.get("test_url", "")
            if test_url:
                base_args += f" --test-url {shlex.quote(test_url)}"
            user_opt = f" --user {shlex.quote(cfg['user'])}"

        # 用户级方式的参数：只动该用户的 $HOME，不需要 root，也不支持导入 Java cacerts
        user_args = base_args
        if action == "install" and cfg["java"]:
            user_args = user_args.replace(" --java", "")
        user_cmd = f"bash {script} {user_args}"

        sudo_stdin = None
        if is_root:
            cmd = f"bash {script} {base_args}{user_opt}"
            self.log(f"[执行] 当前为 root，按系统级{verb}执行\n")
        else:
            self.log("[执行] 当前为普通用户，尝试 sudo 提权…\n")
            rc, _, err = self.exec_simple("sudo -S -v -p ''", cfg["password"] + "\n")
            allowed = False
            if rc == 0:
                # 密码正确不代表允许执行：企业机器的 sudoers 常只放行特定命令，
                # 这里用 sudo -l 预检该命令是否被授权（退出码 0 表示允许）
                check = f"sudo -S -p '' -l bash {script} {base_args}{user_opt}"
                rc2, _, _ = self.exec_simple(check, cfg["password"] + "\n")
                allowed = rc2 == 0
            if allowed:
                # 不依赖 sudo -v 的时间戳缓存（部分系统按会话/进程记录，换会话就失效），
                # 直接让 sudo -S 从 stdin 读取密码
                cmd = f"sudo -S -p '' bash {script} {base_args}{user_opt}"
                sudo_stdin = cfg["password"] + "\n"
                self.log(f"[执行] sudo 可用，按系统级{verb}执行（root 权限）\n")
            else:
                cmd = user_cmd
                if rc == 0:
                    self.log(f"[提示] sudo 未放行该脚本，自动降级为用户级{verb}（只动 $HOME，无需 root）\n")
                else:
                    self.log(f"[提示] 该用户没有 sudo 权限，自动降级为用户级{verb}（只动 $HOME，无需 root）\n")
                if action == "install" and cfg["java"]:
                    self.log("[提示] 用户级安装不支持导入 Java cacerts，已忽略该选项\n")
                reason = err.strip().splitlines()
                if reason:
                    self.log(f"[提示] sudo 返回：{reason[-1]}\n")

        self.log(f"[执行] {cmd}\n\n")
        if sudo_stdin is None:
            code = self.stream_exec(cmd)
        else:
            code, out = self.stream_exec(cmd, sudo_stdin, capture=True)
            # 企业机器常见：密码正确，但 sudoers 只放行特定命令，拒绝执行 bash 脚本。
            # 这种情况自动退回用户级安装。
            if code != 0 and "not allowed to execute" in out:
                self.log(f"\n[提示] sudo 未放行该脚本，自动降级为用户级{verb}（只动 $HOME，无需 root）\n")
                if action == "install" and cfg["java"]:
                    self.log("[提示] 用户级安装不支持导入 Java cacerts，已忽略该选项\n")
                cmd = user_cmd
                self.log(f"[执行] {cmd}\n\n")
                code = self.stream_exec(cmd)
        self.log(f"\n[执行] 远端退出码：{code}\n")
        if code != 0:
            raise RuntimeError(f"{verb}脚本执行失败（退出码 {code}）")

    def cleanup(self):
        if self.client is None:
            return
        try:
            if self.remote_dir:
                self.exec_simple(f"sudo -n rm -rf {self.remote_dir} 2>/dev/null || rm -rf {self.remote_dir}")
            self.exec_simple("sudo -k 2>/dev/null || true", timeout=10)
        except Exception:
            pass
        finally:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None


class App(object):
    def __init__(self, root):
        self.root = root
        self.worker = None
        self.active_action = "install"
        self.msg_q = queue.Queue()

        root.title(APP_TITLE)
        root.geometry("760x560")
        root.minsize(680, 480)

        self.var_host = tk.StringVar()
        self.var_port = tk.StringVar(value="22")
        self.var_user = tk.StringVar(value="root")
        self.var_pass = tk.StringVar()
        self.var_cert = tk.StringVar(value=find_local_cert())
        self.var_test = tk.StringVar(value="https://modelscope.cn")
        self.var_java = tk.BooleanVar(value=False)
        self.var_dry = tk.BooleanVar(value=False)
        self.var_status = tk.StringVar(value="就绪")

        self.build_ui()
        self.root.after(100, self.poll)

    def build_ui(self):
        pad = {"padx": 8, "pady": 4}
        form = ttk.LabelFrame(self.root, text="服务器信息")
        form.pack(fill="x", padx=10, pady=(10, 4))
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="服务器地址").grid(row=0, column=0, sticky="e", **pad)
        ttk.Entry(form, textvariable=self.var_host).grid(row=0, column=1, sticky="we", **pad)

        ttk.Label(form, text="端口").grid(row=0, column=2, sticky="e", **pad)
        ttk.Entry(form, textvariable=self.var_port, width=8).grid(row=0, column=3, sticky="w", **pad)

        ttk.Label(form, text="用户名").grid(row=1, column=0, sticky="e", **pad)
        ttk.Entry(form, textvariable=self.var_user).grid(row=1, column=1, sticky="we", **pad)

        ttk.Label(form, text="密码").grid(row=1, column=2, sticky="e", **pad)
        ttk.Entry(form, textvariable=self.var_pass, show="*").grid(row=1, column=3, sticky="w", **pad)

        cert = ttk.LabelFrame(self.root, text="证书")
        cert.pack(fill="x", padx=10, pady=4)
        cert.columnconfigure(1, weight=1)

        ttk.Entry(cert, textvariable=self.var_cert).grid(row=0, column=0, columnspan=2, sticky="we", **pad)
        ttk.Button(cert, text="浏览…", command=self.pick_cert).grid(row=0, column=2, **pad)

        row = ttk.Frame(cert)
        row.grid(row=1, column=0, columnspan=3, sticky="w", **pad)
        ttk.Checkbutton(row, text="同时导入 Java cacerts", variable=self.var_java).pack(side="left")
        ttk.Checkbutton(row, text="仅预览（--dry-run）", variable=self.var_dry).pack(side="left", padx=12)

        ttk.Label(cert, text="验证地址").grid(row=2, column=0, sticky="e", **pad)
        ttk.Entry(cert, textvariable=self.var_test).grid(
            row=2, column=1, sticky="we", **pad
        )
        ttk.Label(cert, text="安装后用它实测证书是否生效", foreground="gray").grid(
            row=2, column=2, sticky="w", **pad
        )

        actions = ttk.Frame(self.root)
        actions.pack(fill="x", padx=10, pady=4)
        self.btn_start = ttk.Button(actions, text="开始安装", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_uninstall = ttk.Button(actions, text="卸载", command=self.start_uninstall)
        self.btn_uninstall.pack(side="left", padx=8)
        self.btn_cancel = ttk.Button(actions, text="取消", command=self.cancel, state="disabled")
        self.btn_cancel.pack(side="left", padx=8)
        ttk.Label(actions, textvariable=self.var_status).pack(side="right")

        log_frame = ttk.LabelFrame(self.root, text="执行日志")
        log_frame.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.log_text = scrolledtext.ScrolledText(log_frame, height=18, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    def pick_cert(self):
        path = filedialog.askopenfilename(
            title="选择企业根证书",
            filetypes=[("证书文件", "*.pem *.crt *.cer"), ("所有文件", "*.*")],
        )
        if path:
            self.var_cert.set(path)

    def append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def post(self, kind, text):
        self.msg_q.put((kind, text))

    def poll(self):
        try:
            while True:
                kind, text = self.msg_q.get_nowait()
                if kind == "log":
                    self.append_log(text)
                elif kind == "done":
                    self.finish(text == "1")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def validate(self, action="install"):
        host = self.var_host.get().strip()
        user = self.var_user.get().strip()
        cert = self.var_cert.get().strip()
        # 从文档里复制地址时容易带上反引号或引号，这里一并去掉
        test_url = self.var_test.get().strip().strip("`'\" \t")
        if not host:
            return None, "请填写服务器地址"
        if not user:
            return None, "请填写用户名"
        if not self.var_pass.get():
            return None, "请填写密码"
        # 卸载不需要证书
        if action == "install" and (not cert or not os.path.isfile(cert)):
            return None, "请选择有效的证书文件"
        try:
            port = int(self.var_port.get().strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            return None, "端口必须是 1-65535 的整数"
        return {
            "host": host,
            "port": port,
            "user": user,
            "password": self.var_pass.get(),
            "cert": cert,
            "test_url": test_url,
            "java": self.var_java.get(),
            "dry_run": self.var_dry.get(),
            "action": action,
        }, None

    def start(self):
        self.launch("install")

    def start_uninstall(self):
        if not messagebox.askyesno(
            APP_TITLE,
            "确定要从服务器上卸载已安装的企业证书配置吗？\n"
            "（系统级安装需要该用户有 sudo 权限，否则只卸载用户级配置）",
        ):
            return
        self.launch("uninstall")

    def launch(self, action):
        if self.worker and self.worker.is_alive():
            return
        cfg, err = self.validate(action)
        if err:
            messagebox.showwarning(APP_TITLE, err)
            return
        self.active_action = action
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.var_status.set("运行中…")
        self.btn_start.configure(state="disabled")
        self.btn_uninstall.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.worker = RemoteInstaller(cfg, self.post)
        self.worker.start()

    def cancel(self):
        if self.worker and self.worker.is_alive():
            self.worker.cancel.set()
            self.var_status.set("正在取消…")

    def finish(self, ok):
        self.btn_start.configure(state="normal")
        self.btn_uninstall.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        self.var_status.set("完成" if ok else "失败")
        uninstall = getattr(self, "active_action", "install") == "uninstall"
        # 打包后窗口不会自动聚焦，这里弹窗告知结果
        if ok and uninstall:
            messagebox.showinfo(
                APP_TITLE,
                "卸载完成。\n请重新登录，或新开终端后生效（已存在的环境变量不会自动清空）。",
            )
        elif ok:
            messagebox.showinfo(
                APP_TITLE, "证书安装完成。\n请在服务器上新开终端，或执行：source ~/.bashrc"
            )
        else:
            messagebox.showerror(APP_TITLE, f"{'卸载' if uninstall else '安装'}失败，请查看日志。")


def main():
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
