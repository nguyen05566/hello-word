#!/usr/bin/env python3
"""Embryo Caro6 engine wrapper — port từ arena12k_pw.py (đã chạy chuẩn trên gamevh).
Protocol gomocup: RECTSTART 15,19 + BOARD/TURN sync, INFO ponder 1, timeout 2s/nước.
Dùng: python3 embryo_carowe.py  (test độc lập) hoặc import class cho runner."""
import os
import re
import resource
import selectors
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ENGINE_DIR = Path(__file__).resolve().parent / 'embryo-engine'
EMBRYO_BINARY = 'pbrain-embryo'          # aarch64 native (md5 trùng jieqi-core)
EMBRYO_TIMEOUT_TURN = 4000               # 4s/nước mặc định (3-5s)
EMBRYO_MATCH_TIMEOUT = 1800000
ENGINE_AS_LIMIT_MB = int(os.environ.get('CARO_ENGINE_AS_LIMIT_MB', '0') or 0)


def _engine_limits():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if ENGINE_AS_LIMIT_MB > 0:
        limit = ENGINE_AS_LIMIT_MB * 1024 * 1024
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            if hard == resource.RLIM_INFINITY or hard >= limit:
                resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
        except (ValueError, OSError):
            pass


def detect_embryo_binary():
    for name in (f'pbrain-embryo.{os.uname().machine}', 'pbrain-embryo'):
        p = ENGINE_DIR / name
        if p.exists() and p.stat().st_size > 1000:
            return str(p)
    x86 = ENGINE_DIR / 'pbrain-embryo.x86_64'
    qemu = Path('/usr/bin/qemu-x86_64-static')
    if x86.exists() and x86.stat().st_size > 1000 and qemu.exists():
        return str(x86)
    return None


def detect_embryo_cmd():
    x86 = ENGINE_DIR / 'pbrain-embryo.x86_64'
    qemu = Path('/usr/bin/qemu-x86_64-static')
    if os.uname().machine != 'x86_64' and x86.exists() and x86.stat().st_size > 1000 and qemu.exists():
        return [str(qemu), str(x86)]
    b = detect_embryo_binary()
    return [b] if b else None


class EmbryoEngine:
    def __init__(self, timeout_turn=EMBRYO_TIMEOUT_TURN, board_width=15, board_height=19,
                 match_timeout_ms=EMBRYO_MATCH_TIMEOUT):
        self.binary = detect_embryo_binary()
        self.cmd = detect_embryo_cmd()
        self.timeout_turn = timeout_turn
        self.match_timeout_ms = match_timeout_ms
        self.time_left_ms = self.match_timeout_ms
        self._match_start_mono = None
        self.board_width = board_width
        self.board_height = board_height
        self.proc = None
        self.lock = threading.Lock()
        self._buffer = bytearray()
        self.my_side = 1
        self._initialized = False
        self._selector = None
        self._synced = False
        self._expected_history_len = -1
        self.last_message = ''
        self.last_is_terminal = False

    def _init_selector(self):
        self._close_selector()
        if self.proc and self.proc.stdout:
            try:
                self._selector = selectors.DefaultSelector()
                self._selector.register(self.proc.stdout, selectors.EVENT_READ)
            except Exception:
                self._selector = None

    def _close_selector(self):
        if self._selector:
            try:
                self._selector.close()
            except Exception:
                pass
            self._selector = None

    def _death_reason(self):
        if not self.proc:
            return ''
        rc = self.proc.poll()
        if rc is None:
            return ''
        if rc < 0:
            try:
                name = signal.Signals(-rc).name
            except ValueError:
                name = str(-rc)
            return f'SIG{name}'
        return f'exit {rc}'

    def _send_time_infos(self):
        self._send(f'INFO timeout_turn {self.timeout_turn}')
        self._send(f'INFO timeout_match {self.match_timeout_ms}')
        self._send(f'INFO time_left {self.time_left_ms}')

    def _send(self, cmd):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write((cmd + '\n').encode('utf-8'))
                self.proc.stdin.flush()
            except Exception:
                pass

    def _read_line(self, timeout=10.0):
        if not self.proc or self.proc.poll() is not None:
            return ''
        deadline = time.monotonic() + timeout
        while True:
            idx = self._buffer.find(b'\n')
            if idx >= 0:
                line_bytes = bytes(self._buffer[:idx]).strip()
                del self._buffer[:idx + 1]
                return line_bytes.decode('utf-8', errors='replace')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ''
            try:
                if self._selector:
                    ready = self._selector.select(timeout=min(remaining, 0.1))
                else:
                    sel = selectors.DefaultSelector()
                    sel.register(self.proc.stdout, selectors.EVENT_READ)
                    ready = sel.select(timeout=min(remaining, 0.1))
                    sel.close()
                if ready:
                    chunk = os.read(self.proc.stdout.fileno(), 4096)
                    if not chunk:
                        return ''
                    self._buffer.extend(chunk)
            except Exception:
                return ''

    def _drain_output(self):
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            line = self._read_line(timeout=0.05)
            if not line:
                break

    def start_game(self, my_symbol=1):
        with self.lock:
            self._match_start_mono = time.monotonic()
            self.time_left_ms = self.match_timeout_ms
            if self.proc and self.proc.poll() is None:
                self._send('RESTART')
                for _ in range(5):
                    if self._read_line(timeout=0.5).upper() == 'OK':
                        break
                self._send('RECTSTART 15,19')
                for _ in range(5):
                    if self._read_line(timeout=0.5).upper() == 'OK':
                        break
                self._synced = False
                self._expected_history_len = -1
                self._send_time_infos()
                self._send('INFO ponder 1')
                self.my_side = my_symbol
                self._initialized = True
                return True

            self._synced = False
            self._expected_history_len = -1
            reason = self._death_reason()
            if reason:
                print(f'[embryo] engine đã chết ({reason}) — khởi động lại', flush=True)
            self._stop_unlocked()
            if not self.cmd:
                return False
            try:
                self.proc = subprocess.Popen(
                    self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, cwd=str(ENGINE_DIR),
                    preexec_fn=_engine_limits)
                self._buffer = bytearray()
                self._init_selector()
                self.my_side = my_symbol
                self._send('RECTSTART 15,19')
                for _ in range(10):
                    if self._read_line(timeout=1.0).upper() == 'OK':
                        break
                self._send_time_infos()
                self._send('INFO ponder 1')
                time.sleep(0.2)
                self._drain_output()
                self._initialized = True
                return True
            except Exception:
                self._stop_unlocked()
                return False

    def get_move(self, board_history, my_side, timeout_turn=None):
        """board_history: [[x,y,sym],...] sym 0/1 theo gamevh; trả (x,y) hoặc None."""
        with self.lock:
            try:
                if timeout_turn is not None:
                    self.timeout_turn = max(200, int(timeout_turn))
                if not self._initialized or not self.proc or self.proc.poll() is not None:
                    reason = self._death_reason()
                    if reason:
                        print(f'[embryo] engine chết ({reason}) — mất nước, fallback JS', flush=True)
                    return None
                self.my_side = my_side

                if self._match_start_mono is not None:
                    elapsed_ms = int((time.monotonic() - self._match_start_mono) * 1000)
                    self.time_left_ms = max(self.match_timeout_ms - elapsed_ms, self.timeout_turn)
                else:
                    self._match_start_mono = time.monotonic()

                self._send_time_infos()
                t0 = time.monotonic()
                self.last_message = ''
                self.last_is_terminal = False

                can_use_turn = self._synced and len(board_history) == self._expected_history_len + 1
                if can_use_turn:
                    last_x, last_y, _ = board_history[-1]
                    self._send(f'TURN {last_x},{last_y}')
                else:
                    self._send('BOARD')
                    for (x, y, sym) in board_history:
                        c = 1 if sym == self.my_side else 2
                        self._send(f'{x},{y},{c}')
                    self._send('DONE')

                deadline = time.monotonic() + (self.timeout_turn / 1000.0) + 2.0
                while time.monotonic() < deadline:
                    line = self._read_line(timeout=0.1)
                    if not line:
                        continue
                    if line.startswith(('MESSAGE', 'ERROR', 'DEBUG')):
                        if line.startswith('MESSAGE'):
                            self.last_message = line
                            if re.search(r'\bev\s+[+-]M\d*\b', line, re.I):
                                self.last_is_terminal = True
                        continue
                    m = re.match(r'^\s*(\d+)\s*,\s*(\d+)\s*$', line)
                    if m:
                        mx, my = int(m.group(1)), int(m.group(2))
                        if not (0 <= mx < self.board_width and 0 <= my < self.board_height):
                            continue
                        self._synced = True
                        self._expected_history_len = len(board_history) + 1
                        self.time_left_ms = max(self.time_left_ms - int((time.monotonic() - t0) * 1000),
                                                self.timeout_turn)
                        return (mx, my)
                self._synced = False
                return None
            except Exception:
                self._synced = False
                return None

    def _stop_unlocked(self):
        if self.proc:
            try:
                self._send('END')
            except Exception:
                pass
            try:
                self.proc.terminate()
                self.proc.wait(3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
            self._initialized = False
        self._close_selector()

    def stop(self):
        with self.lock:
            self._stop_unlocked()


if __name__ == '__main__':
    eng = EmbryoEngine()
    assert eng.binary, 'không tìm thấy binary pbrain-embryo'
    ok = eng.start_game(my_symbol=0)
    print('start_game:', ok)
    # Bàn trống → engine trả nước đầu (nên là tâm 7,9)
    mv = eng.get_move([], 0)
    print('bàn trống →', mv)
    # Đối thủ đã đánh tâm (auto stone), mình là quân 0 đi sau
    hist = [[7, 9, 1]]
    mv = eng.get_move(hist, 0)
    print('sau auto tâm đối thủ →', mv, '(sync F lần đầu)')
    hist.append([mv[0], mv[1], 0]) if mv else None
    # TURN fast-path
    if mv:
        hist.append([6, 8, 1])
        mv2 = eng.get_move(hist, 0)
        print('TURN fast-path →', mv2, '(sync T)')
    # BOARD resync giữa chừng
    hist2 = [[7, 9, 1], [5, 7, 0], [6, 8, 1]]
    mv3 = eng.get_move(hist2, 0)
    print('BOARD resync →', mv3)
    eng.stop()
    print('OK')
