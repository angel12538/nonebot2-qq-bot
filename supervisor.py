r"""NoneBot2 守护进程。

职责：
1. 拉起 bot.py 并在其退出后自动重启（含被手动杀掉的场景）；
2. 监视 .env（内容哈希 + 修改时间），变更后自动重启 bot；
3. 单实例运行，写 PID 文件；日志写 logs/supervisor.log。

用法：
    pythonw.exe -I -X utf8 -B system_python.py supervisor
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = Path(sys.executable).with_name("python.exe")
LAUNCHER = ROOT / "system_python.py"
ENV = ROOT / ".env"
LOG_DIR = ROOT / "logs"
SUP_LOG = LOG_DIR / "supervisor.log"
BOT_OUT = LOG_DIR / "bot.out.log"
BOT_ERR = LOG_DIR / "bot.err.log"
SELF_PID = ROOT / "supervisor.pid"
CHILD_PID = ROOT / "bot.pid"

INTERVAL = float(os.getenv("SUPERVISOR_INTERVAL", "3"))
BACKOFF_MIN = float(os.getenv("SUPERVISOR_BACKOFF_MIN", "5"))
BACKOFF_MAX = float(os.getenv("SUPERVISOR_BACKOFF_MAX", "60"))
STABLE_AFTER = 60.0

CREATE_NO_WINDOW = 0x08000000


def log(msg: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    try:
        if SUP_LOG.exists() and SUP_LOG.stat().st_size > 5 * 1024 * 1024:
            backup = SUP_LOG.with_suffix(".log.1")
            if backup.exists():
                backup.unlink()
            SUP_LOG.rename(backup)
        with open(SUP_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


MAX_LOG_BYTES = 10 * 1024 * 1024


def rotate_logs() -> None:
    """bot 启动前检查日志，超过 10MB 就滚动为 .1，只保留一份历史。"""
    for path in (BOT_OUT, BOT_ERR):
        try:
            if not (path.exists() and path.stat().st_size > MAX_LOG_BYTES):
                continue
        except Exception as exc:
            log(f"日志轮转失败: {exc}")
            continue

        backup = path.with_name(path.name + ".1")
        for attempt in range(3):
            try:
                path.replace(backup)
                log(f"日志轮转: {path.name} -> {backup.name}")
                break
            except PermissionError as exc:
                if attempt < 2:
                    time.sleep(0.2)
                    continue
                log(f"日志轮转失败（已重试 3 次，跳过本次）: {exc}")
            except Exception as exc:
                log(f"日志轮转失败: {exc}")
                break


def pid_alive(pid: int) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        return str(pid) in out
    except Exception:
        return False


def kill_tree(pid: int) -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        log(f"kill_tree 失败: {exc}")


def env_fingerprint():
    try:
        data = ENV.read_bytes()
        return (hashlib.sha256(data).hexdigest(), ENV.stat().st_mtime)
    except FileNotFoundError:
        return (None, None)


def already_running() -> bool:
    if not SELF_PID.exists():
        return False
    try:
        pid = int(SELF_PID.read_text().strip())
    except Exception:
        return False
    return pid != os.getpid() and pid_alive(pid)


class Bot:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.started_at = 0.0
        self.backoff = BACKOFF_MIN

    def start(self, reason: str) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        rotate_logs()
        with open(BOT_OUT, "ab") as out, open(BOT_ERR, "ab") as err:
            self.proc = subprocess.Popen(
                [str(PYTHON), "-I", "-X", "utf8", "-B", str(LAUNCHER), "bot"],
                cwd=str(ROOT),
                stdout=out,
                stderr=err,
                creationflags=CREATE_NO_WINDOW,
            )
        self.started_at = time.time()
        CHILD_PID.write_text(str(self.proc.pid), encoding="utf-8")
        log(f"启动 NoneBot2 (pid={self.proc.pid}) 原因: {reason}")

    def stop(self, timeout: float = 10.0) -> None:
        if self.proc and self.proc.poll() is None:
            pid = self.proc.pid
            kill_tree(pid)
            try:
                self.proc.wait(timeout=timeout)
            except Exception:
                pass
            log(f"已停止 NoneBot2 (pid={pid})")
        self.proc = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def main() -> None:
    if already_running():
        log("已有守护进程在运行，本次退出")
        return

    SELF_PID.write_text(str(os.getpid()), encoding="utf-8")
    log(f"守护进程启动 pid={os.getpid()} interval={INTERVAL}s")

    bot = Bot()
    last_fp = env_fingerprint()
    bot.start("守护进程启动")

    while True:
        time.sleep(INTERVAL)

        fp = env_fingerprint()
        if fp != last_fp:
            log(".env 内容变化，重启 NoneBot2")
            last_fp = fp
            bot.stop()
            bot.start(".env 已修改")
            bot.backoff = BACKOFF_MIN
            continue

        if bot.running():
            if time.time() - bot.started_at > STABLE_AFTER:
                bot.backoff = BACKOFF_MIN
            continue

        code = bot.proc.returncode if bot.proc else None
        log(f"检测到 NoneBot2 已退出 (code={code})，{bot.backoff:.0f}s 后重启")
        time.sleep(bot.backoff)
        bot.start(f"进程退出 code={code}")
        bot.backoff = min(bot.backoff * 2, BACKOFF_MAX)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("收到中断信号，退出")
    except Exception as exc:
        log(f"守护进程异常: {exc}")
        raise
