#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""native_caro_daemon.py — chạy native_caro_bot.py như daemon có thời hạn.

- Chạy bot trong --duration giây (mặc định 3600 = 1 giờ).
- Nếu bot thoát do lỗi tạm thời (mất WS, timeout...) thì tự khởi động lại
  với backoff 5 → 15 → 30 → 60s.
- Nếu bot thoát rc=3 (thiếu xu / tài khoản không đăng nhập được) thì dừng hẳn.
- Hết giờ hoặc nhận SIGTERM/SIGINT: gửi SIGINT để bot đóng WS + dừng engine sạch.

Chạy nền:
  setsid nohup python3 -u native_caro_daemon.py --duration 3600 \
      > /tmp/opencode/native_caro_daemon.log 2>&1 < /dev/null &
"""
import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PID_FILE = Path(os.environ.get('GVH_PID_FILE', '/tmp/opencode/native_caro_daemon.pid'))


def generate_random_imei():
    return secrets.token_hex(8)


def resolve_imei(val):
    s = (val or "").strip()
    if not s or s.lower() in ("auto", "random"):
        return generate_random_imei()
    return s


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] [daemon] {msg}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Daemon chạy native Caro bot có thời hạn")
    ap.add_argument("--duration", type=int, default=3600, help="thời gian chạy (giây)")
    ap.add_argument("--user", default=os.environ.get("GVH_USER", ""))
    ap.add_argument("--password", default=os.environ.get("GVH_PASS", ""))
    ap.add_argument("--bet-id", type=int, default=7)
    ap.add_argument("--name", default="")
    ap.add_argument("--imei", default=os.environ.get("GVH_IMEI", os.environ.get("GAMEVH_DEVICE_ID", "auto")),
                    help="IMEI/device id (mặc định 'auto' = đổi ngẫu nhiên mỗi lần chạy)")
    ap.add_argument("--engine", choices=["embryo", "alphagomoku"],
                    default=os.environ.get("GVH_ENGINE", "embryo"))
    ap.add_argument("--ag-rule", type=int, default=int(os.environ.get("AG_RULE", "8")))
    ap.add_argument("--timeout-turn", type=int, default=None)
    ap.add_argument("--timeout-turn-min", type=int, default=3000)
    ap.add_argument("--timeout-turn-max", type=int, default=5000)
    ap.add_argument("--move-delay-min", type=float, default=0.0)
    ap.add_argument("--move-delay-max", type=float, default=0.0)
    ap.add_argument("--min-move-seconds", type=float, default=2.0)
    ap.add_argument("--win-loss-delay", type=float, default=2.0)
    ap.add_argument("--chat", action="store_true", help="bật chat bàn nhẹ cho bot")
    ap.add_argument("--no-chat", action="store_true", help="tắt hoàn toàn chat/biểu cảm")
    ap.add_argument("--backoff", default="5,15,30,60")
    args = ap.parse_args()

    if not args.user or not args.password:
        log("✗ Thiếu tài khoản (--user/--password hoặc biến môi trường GVH_USER/GVH_PASS)")
        return 3

    backoff = [int(x) for x in args.backoff.split(",") if x.strip()]
    if not backoff:
        backoff = [5, 15, 30, 60]
    duration = max(1, args.duration)
    start = time.time()
    deadline = start + duration

    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(str(os.getpid()))
    except Exception:
        pass

    stop = {"flag": False}

    def on_signal(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log(f"bắt đầu — duration={duration}s pid={os.getpid()} "
        f"kết thúc dự kiến {time.strftime('%H:%M:%S', time.localtime(deadline))}")
    log(f"user={args.user} bet_id={args.bet_id} engine={args.engine} ag_rule={args.ag_rule} imei_mode={args.imei} backoff={backoff}")

    child = None
    consecutive = 0
    exit_code = 0

    try:
        while not stop["flag"] and time.time() < deadline:
            remaining = deadline - time.time()
            if remaining < 5:
                break
            run_imei = resolve_imei(args.imei)
            child_env = os.environ.copy()
            child_env["GVH_USER"] = args.user
            child_env["GVH_PASS"] = args.password
            cmd = [
                sys.executable, "-u", str(ROOT / "native_caro_bot.py"),
                "--bet-id", str(args.bet_id), "--name", args.name,
                "--imei", run_imei,
                "--engine", args.engine,
                "--ag-rule", str(args.ag_rule),
                "--timeout-turn-min", str(args.timeout_turn_min),
                "--timeout-turn-max", str(args.timeout_turn_max),
                "--move-delay-min", str(args.move_delay_min),
                "--move-delay-max", str(args.move_delay_max),
                "--min-move-seconds", str(args.min_move_seconds),
                "--win-loss-delay", str(args.win_loss_delay),
            ]
            if args.timeout_turn is not None:
                cmd.extend(["--timeout-turn", str(args.timeout_turn)])
            if args.chat:
                cmd.append("--chat")
            if args.no_chat:
                cmd.append("--no-chat")
            log(f"khởi động bot (còn {int(remaining)}s, imei={run_imei})")
            run_started = time.time()
            try:
                child = subprocess.Popen(cmd, cwd=str(ROOT), env=child_env, stdin=subprocess.DEVNULL)
            except Exception as e:
                log(f"không khởi động được bot: {type(e).__name__}: {e}")
                child = None
                rc = 1
            else:
                while child.poll() is None:
                    if stop["flag"] or time.time() >= deadline:
                        log("hết giờ/dừng — gửi SIGINT cho bot")
                        try:
                            child.send_signal(signal.SIGINT)
                        except ProcessLookupError:
                            pass
                        try:
                            child.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            log("bot chưa thoát sau 8s — kill")
                            try:
                                child.kill()
                            except Exception:
                                pass
                            child.wait()
                        break
                    time.sleep(0.5)
                rc = child.returncode

            if stop["flag"] or time.time() >= deadline:
                break

            lived = time.time() - run_started
            if lived >= 600:
                consecutive = 0
            consecutive += 1
            if rc == 3:
                log("bot thoát rc=3 (thiếu xu hoặc lỗi đăng nhập nghiêm trọng) — dừng daemon")
                exit_code = 3
                break
            delay = backoff[min(consecutive - 1, len(backoff) - 1)]
            log(f"bot thoát rc={rc} sau {int(lived)}s — khởi động lại sau {delay}s")
            until = min(time.time() + delay, deadline)
            while time.time() < until and not stop["flag"]:
                time.sleep(0.5)
    finally:
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signal.SIGINT)
                child.wait(timeout=8)
            except Exception:
                try:
                    child.kill()
                except Exception:
                    pass
        try:
            PID_FILE.unlink()
        except Exception:
            pass
        log(f"daemon kết thúc — chạy {int(time.time() - start)}s rc={exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
