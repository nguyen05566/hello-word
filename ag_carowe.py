#!/usr/bin/env python3
"""AlphaGomoku (pbrain) engine adapter cho Caro GameVH (rule 8 = CARO6).

- Hỗ trợ chạy native trên x86_64 (GitHub Actions ubuntu-latest / Linux x86_64)
  và tự fallback qua qemu-x86_64(-static) + x86root khi chạy trên máy aarch64.
- Dùng `start 15` + `info rule 8` (CARO6).
- Bàn GameVH Caro là 15x19; cắt cửa sổ 15x15 trượt theo nước đi gần nhất và
  cân bằng parity trước khi gửi `board ... DONE`.
"""
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ENGINE_DIR = Path(os.environ.get("AG_ENGINE_DIR", str(Path(__file__).resolve().parent / "ag-engine")))
BINARY_NAME = os.environ.get("AG_BINARY", "pbrain-AlphaGomoku")
DEFAULT_QEMU_ROOT = Path(os.environ.get("AG_QEMU_ROOT", "/tmp/opencode/ag/x86root"))

WINDOW = 15
CROSS, CIRCLE = 1, 0
AG_RULE = int(os.environ.get("AG_RULE", "8"))  # 8 = CARO6
AG_TIMEOUT_TURN = int(os.environ.get("AG_TIMEOUT_TURN_MS", "4000"))
AG_MATCH_TIMEOUT = 1800000
MOVE_RE = re.compile(r"^\s*(\d+)\s*,\s*(\d+)\s*$")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] [ag] {msg}", flush=True)


def detect_ag_cmd(engine_dir=None, binary_name=BINARY_NAME):
    edir = Path(engine_dir or ENGINE_DIR)
    bin_path = edir / binary_name
    if not bin_path.exists() or bin_path.stat().st_size < 1000:
        return None, None, {}

    arch = os.uname().machine
    if arch == "x86_64":
        return str(bin_path), [str(bin_path)], {}

    qemu = None
    for candidate in (
        os.environ.get("AG_QEMU", ""),
        "/usr/bin/qemu-x86_64-static",
        "/usr/bin/qemu-x86_64",
        shutil.which("qemu-x86_64-static") or "",
        shutil.which("qemu-x86_64") or "",
    ):
        if candidate and Path(candidate).exists():
            qemu = candidate
            break
    if not qemu:
        return None, None, {}

    cmd = [qemu]
    extra_env = {}
    qroot = DEFAULT_QEMU_ROOT
    if qroot.exists():
        cmd.extend(["-L", str(qroot)])
        lib_dir = qroot / "usr/lib/x86_64-linux-gnu"
        if lib_dir.exists():
            extra_env["LD_LIBRARY_PATH"] = str(lib_dir)
    cmd.append(str(bin_path))
    return str(bin_path), cmd, extra_env


class AlphaGomokuEngine:
    def __init__(self, engine_dir=None, timeout_turn=AG_TIMEOUT_TURN,
                 board_width=15, board_height=19, match_timeout_ms=AG_MATCH_TIMEOUT,
                 rule=AG_RULE, warmup=True):
        self.engine_dir = Path(engine_dir or ENGINE_DIR)
        self.timeout_turn = max(500, int(timeout_turn))
        self.match_timeout_ms = int(match_timeout_ms)
        self.time_left_ms = self.match_timeout_ms
        self._match_start_mono = None
        self.rule = int(rule)
        self.board_w = int(board_width)
        self.board_h = int(board_height)
        self.my_symbol = CROSS

        self.binary, self.cmd, self.extra_env = detect_ag_cmd(self.engine_dir)
        self.lock = threading.RLock()
        self.proc = None
        self.q = queue.Queue()
        self.alive = False
        self._warmed = False
        self.last_message = ""
        self.last_is_terminal = False

        if warmup and self.cmd:
            self._spawn()
            try:
                if self._init_protocol():
                    self._warmup()
            except Exception as e:
                log(f"warmup sớm lỗi: {type(e).__name__}: {e}")

    def _spawn(self):
        self._stop_unlocked()
        if not self.cmd:
            return
        env = dict(os.environ)
        env.update(self.extra_env)
        log(f"spawn {' '.join(self.cmd)} (cwd={self.engine_dir})")
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=str(self.engine_dir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.q = queue.Queue()
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.q.put(line)
        except Exception:
            pass
        finally:
            self.alive = False
            self.q.put(None)

    def _stop_unlocked(self):
        self.alive = False
        p = getattr(self, "proc", None)
        if p is not None:
            try:
                if p.poll() is None and p.stdin:
                    p.stdin.write(b"end\n")
                    p.stdin.flush()
            except Exception:
                pass
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        self.proc = None

    def stop(self):
        with self.lock:
            self._stop_unlocked()

    def _send(self, line):
        if self.proc and self.proc.poll() is None:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()

    def _drain(self):
        n = 0
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self.alive = False
                break
            n += 1
        return n

    def _wait_ok(self, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                item = self.q.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                return False
            if item is None:
                self.alive = False
                return False
            if item.upper() == "OK":
                return True
            if item.startswith("ERROR"):
                log(f"engine error: {item}")
                return False
        return False

    def _wait_move(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                item = self.q.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                return None
            if item is None:
                self.alive = False
                return None
            if item.startswith(("MESSAGE", "DEBUG", "INFO", "UNKNOWN")):
                if item.startswith("MESSAGE"):
                    self.last_message = item
                    if re.search(r"\bev\s+(?:[+-]?INF|[WL]\d+)\b|\bwinrate\s+(?:99(?:\.\d+)?|100(?:\.0+)?|0(?:\.0+)?)\b", item, re.I):
                        self.last_is_terminal = True
                continue
            if item.startswith("ERROR"):
                log(f"engine error: {item}")
                return None
            m = MOVE_RE.match(item)
            if m:
                return int(m.group(1)), int(m.group(2))
        return None

    def _init_protocol(self):
        self._send("start 15")
        if not self._wait_ok(15.0):
            log("start 15 thất bại")
            return False
        self._send(f"info rule {self.rule}")
        self._send(f"info timeout_turn {self.timeout_turn}")
        self._send(f"info timeout_match {self.match_timeout_ms}")
        self._send(f"info time_left {self.time_left_ms}")
        return True

    def _warmup(self):
        if self._warmed:
            return
        t0 = time.time()
        self._send("info timeout_turn 1500")
        self._send("begin")
        mv = self._wait_move(90.0)
        log(f"warmup xong sau {time.time() - t0:.1f}s (rule={self.rule} move={mv})")
        self._warmed = True
        self._send(f"info timeout_turn {self.timeout_turn}")

    def _ensure_ready(self):
        if self.proc is None or self.proc.poll() is not None or not self.alive:
            log("engine chết — khởi động lại")
            self._spawn()
            self._warmed = False
            if not self._init_protocol():
                return False
            self._warmup()
            return True
        return True

    def set_board_size(self, w, h):
        with self.lock:
            self.board_w, self.board_h = int(w), int(h)

    def start_game(self, my_symbol=1):
        with self.lock:
            self.my_symbol = my_symbol
            self._match_start_mono = time.monotonic()
            self.time_left_ms = self.match_timeout_ms
            if not self._ensure_ready():
                return False
            self._drain()
            if not self._init_protocol():
                return False
            if not self._warmed:
                self._warmup()
            return True

    def _choose_top(self, history, last_y):
        h = self.board_h
        if h <= WINDOW:
            return 0
        lo = max(0, last_y - (WINDOW - 1))
        hi = min(h - WINDOW, last_y)
        best_top, best_key = lo, None
        center = WINDOW // 2
        for top in range(lo, hi + 1):
            cnt = sum(1 for (_x, y, _s) in history if top <= y < top + WINDOW)
            key = (cnt, -abs(top + center - last_y))
            if best_key is None or key > best_key:
                best_key, best_top = key, top
        return best_top

    def _build_board(self, history, top):
        lo, hi = top, top + WINDOW
        own, opp = [], []
        for (x, y, sym) in history:
            if not (lo <= y < hi):
                continue
            (own if sym == self.my_symbol else opp).append((x, y))
        target = 0 if (history and history[0][2] == self.my_symbol) else -1
        diff = (len(own) - len(opp)) - target
        if diff != 0 and history:
            lx, ly = history[-1][0], history[-1][1]
            pool = own if diff > 0 else opp
            drop = set(sorted(pool, key=lambda m: -(abs(m[0] - lx) + abs(m[1] - ly)))[:abs(diff)])
            if diff > 0:
                own = [m for m in own if m not in drop]
            else:
                opp = [m for m in opp if m not in drop]
            log(f"crop window top={top}: bỏ {abs(diff)} quân để cân parity")
        own = [(x, y - top) for (x, y) in own]
        opp = [(x, y - top) for (x, y) in opp]
        return own, opp

    def get_move(self, board_history, my_side, timeout_turn=None):
        with self.lock:
            try:
                if timeout_turn is not None:
                    self.timeout_turn = max(500, int(timeout_turn))
                if not self._ensure_ready():
                    return None
                self.my_symbol = my_side
                self._drain()
                if self._match_start_mono is not None:
                    elapsed_ms = int((time.monotonic() - self._match_start_mono) * 1000)
                    self.time_left_ms = max(self.match_timeout_ms - elapsed_ms, self.timeout_turn)
                else:
                    self._match_start_mono = time.monotonic()

                self._send(f"info timeout_turn {self.timeout_turn}")
                self._send(f"info time_left {self.time_left_ms}")
                self.last_message = ""
                self.last_is_terminal = False

                if not board_history:
                    self._send("begin")
                    mv = self._wait_move(max(8.0, self.timeout_turn / 1000.0 + 10.0))
                    if mv is None:
                        return None
                    ex, ey = mv
                    top = self._choose_top(board_history, self.board_h // 2)
                    x, y = ex, ey + top
                    if 0 <= x < self.board_w and 0 <= y < self.board_h:
                        return x, y
                    return None

                last_y = board_history[-1][1]
                top = self._choose_top(board_history, last_y)
                own, opp = self._build_board(board_history, top)
                piece = {}
                for m in own:
                    piece[m] = 1
                for m in opp:
                    piece[m] = 2

                self._send("board")
                for (x, y, _sym) in board_history:
                    if top <= y < top + WINDOW:
                        p = piece.get((x, y - top))
                        if p:
                            self._send(f"{x},{y - top},{p}")
                self._send("DONE")

                mv = self._wait_move(max(8.0, self.timeout_turn / 1000.0 + 10.0))
                if mv is None:
                    log("engine không trả nước")
                    return None
                ex, ey = mv
                x, y = ex, ey + top
                if not (0 <= x < self.board_w and 0 <= y < self.board_h):
                    log(f"engine trả ngoài bàn ({ex},{ey}) top={top}")
                    return None
                if any((hx, hy) == (x, y) for (hx, hy, _s) in board_history):
                    log(f"engine trả ô đã có quân ({x},{y})")
                    return None
                self.time_left_ms = max(self.time_left_ms - self.timeout_turn, self.timeout_turn)
                return x, y
            except Exception as e:
                log(f"get_move lỗi: {type(e).__name__}: {e}")
                return None


if __name__ == "__main__":
    eng = AlphaGomokuEngine(timeout_turn=3000, rule=8, warmup=True)
    assert eng.binary, "không tìm thấy binary pbrain-AlphaGomoku"
    ok = eng.start_game(my_symbol=0)
    print("start_game:", ok)
    mv = eng.get_move([[7, 9, 1]], 0, timeout_turn=3000)
    print("sau (7,9) ->", mv)
    assert mv is not None
    eng.stop()
    print("OK")
