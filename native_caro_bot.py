#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""native_caro_bot.py — bot Caro GameVH thuần native APK (LOGIN_EX 601) + Embryo.

Đăng nhập bằng frame native LOGIN_EX (IMEI/device id), vào Lobby.caro.0,
tạo bàn theo betId (mặc định 7 = 4000 xu), chờ đối thủ và tự chơi bằng
EmbryoEngine (pbrain-embryo, bàn 15x19).

Chạy thử:
  GVH_USER=<user> GVH_PASS='<pass>' python3 native_caro_bot.py --bet-id 7
  python3 native_caro_bot.py --help

Ghi chú:
- Không dùng cookie/web session; mọi thứ đi qua wss://vh9.me/ws/gameServer
  với header User-Agent của APK.
- Không gửi LEAVE_PLACE; sau GAMEOVER chỉ gửi SET_READY để chơi ván mới
  hoặc chờ người mới vào bàn.
"""
import argparse
import os
import random
import secrets
import struct
import sys
import time
from collections import defaultdict, deque

from websockets.sync.client import connect

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from embryo_carowe import EmbryoEngine  # noqa: E402
from ag_carowe import AlphaGomokuEngine  # noqa: E402

WS_URL = "wss://vh9.me/ws/gameServer"
USER_AGENT = "gamevh-5.0.3 gdx websocket android"
DEFAULT_IMEI = "auto"


def generate_random_imei():
    return secrets.token_hex(8)


def resolve_imei(val):
    s = (val or "").strip()
    if not s or s.lower() in ("auto", "random"):
        return generate_random_imei()
    return s
BET_LADDER = [20, 40, 100, 200, 400, 1000, 2000, 4000, 10000, 20000, 40000, 100000]

CMD = {
    300: "PONG", 301: "PING",
    314: "SET_CLIENT_MODE", 405: "CREATE_RULE", 406: "PLAYER_ENTERED",
    407: "PLAYER_EXITED", 413: "LIST_BET_AMT", 415: "TABLE_IN_ROOM_CHANGED",
    416: "SLOT_IN_TABLE_CHANGED", 417: "START_MATCH", 418: "GAMEOVER",
    419: "ENTER_STATE", 420: "SET_TURN", 421: "SET_PLAYER_STATUS",
    422: "SET_PLAYER_POINT", 431: "BALANCE_CHANGED", 432: "OWNER_CHANGED",
    433: "GET_TABLE_DATA_EX", 434: "SET_READY", 435: "ENTER_PATH_PLACE",
    436: "SCORE_CHANGED", 502: "PLAY", 529: "MOVE", 534: "SURRENDER",
    601: "LOGIN_EX", 604: "PLAYER_PROFILE", 606: "LIST_TABLE_PLAYER",
}
# Các cmd là request-response (có status byte sau cmd id).
RESPONSE_CMDS = {314, 401, 402, 405, 409, 413, 433, 434, 435, 502, 601, 604, 606}


class FatalError(RuntimeError):
    """Lỗi không nên tự khởi động lại (vd: tài khoản bị khóa/sai đăng nhập)."""


class InsufficientBalance(FatalError):
    """Không đủ xu để tạo bàn cược đã chọn."""


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ------------------------- codec thuận (outbound) -------------------------
def p_u8(v):
    return struct.pack(">B", v & 0xFF)


def p_i8(v):
    return struct.pack(">b", v)


def p_u16(v):
    return struct.pack(">H", v & 0xFFFF)


def p_i16(v):
    return struct.pack(">h", v)


def p_i32(v):
    return struct.pack(">i", v)


def p_i64(v):
    return struct.pack(">q", v)


def p_ascii(s):
    b = (s or "").encode("latin-1", "replace")
    return p_u8(len(b)) + b


def p_string(s):
    b = (s or "").encode("utf-16-be")
    return p_u16(len(b) // 2) + b


def make_frame(cmd, payload=b""):
    return p_u16(cmd) + payload


# ------------------------- codec nghịch (inbound) -------------------------
class Reader:
    def __init__(self, buf):
        self.buf = buf
        self.off = 0

    def rem(self):
        return len(self.buf) - self.off

    def need(self, n):
        if self.off + n > len(self.buf):
            raise ValueError(f"read overflow off={self.off} need={n} len={len(self.buf)}")

    def u8(self):
        self.need(1)
        v = self.buf[self.off]
        self.off += 1
        return v

    def i8(self):
        v = self.u8()
        return v - 256 if v > 127 else v

    def u16(self):
        self.need(2)
        v = struct.unpack(">H", self.buf[self.off:self.off + 2])[0]
        self.off += 2
        return v

    def i16(self):
        self.need(2)
        v = struct.unpack(">h", self.buf[self.off:self.off + 2])[0]
        self.off += 2
        return v

    def i32(self):
        self.need(4)
        v = struct.unpack(">i", self.buf[self.off:self.off + 4])[0]
        self.off += 4
        return v

    def i64(self):
        self.need(8)
        v = struct.unpack(">q", self.buf[self.off:self.off + 8])[0]
        self.off += 8
        return v

    def ascii(self):
        n = self.u8()
        self.need(n)
        s = self.buf[self.off:self.off + n].decode("latin-1", "replace")
        self.off += n
        return s

    def string(self):
        n = self.u16()
        self.need(n * 2)
        s = self.buf[self.off:self.off + n * 2].decode("utf-16-be", "replace")
        self.off += n * 2
        return s

    def read_bytes(self):
        n = self.u16()
        self.need(n)
        b = bytes(self.buf[self.off:self.off + n])
        self.off += n
        return b

    def raw(self, n):
        self.need(n)
        b = bytes(self.buf[self.off:self.off + n])
        self.off += n
        return b


def decode_rle(rle, w, h):
    grid = [[-1] * w for _ in range(h)]
    stones = []
    pos = 0
    for v in rle:
        if pos >= w * h:
            break
        if v > 127:
            pos += 256 - v
        else:
            y, x = divmod(pos, w)
            if 0 <= x < w and 0 <= y < h:
                grid[y][x] = v
                stones.append([x, y, v])
            pos += 1
    return grid, stones


class NativeCaroBot:
    def __init__(self, user, password, bet_id=7, table_name="",
                 imei=None, engine=None, max_games=0, join_table=None,
                 table_password="", once=False, verbose_frames=False,
                 move_delay_min=0.0, move_delay_max=0.0,
                 timeout_turn_min=3000, timeout_turn_max=5000,
                 min_move_seconds=2.0, win_loss_delay=2.0):
        self.user = user
        self.password = password
        self.bet_id = bet_id
        self.table_name = table_name
        self.table_password = table_password or ""
        self.imei = resolve_imei(imei)
        self.engine = engine
        self.max_games = max_games
        self.once = once
        self.join_table = join_table
        self.verbose_frames = verbose_frames
        self.move_delay_min = max(0.0, float(move_delay_min))
        self.move_delay_max = max(self.move_delay_min, float(move_delay_max))
        self.timeout_turn_min = max(200, int(timeout_turn_min))
        self.timeout_turn_max = max(self.timeout_turn_min, int(timeout_turn_max))
        self.min_move_seconds = max(0.0, float(min_move_seconds))
        self.win_loss_delay = max(0.0, float(win_loss_delay))

        self.ws = None
        self.pid = None
        self.balance = None
        self.table_id = None
        self.at_table = False
        self.room_entered = False
        self.my_slot = None
        self.my_symbol = None
        self.my_name = None
        self.playing = False
        self.turn_slot = None
        self.w, self.h = 15, 19
        self.grid = [[-1] * self.w for _ in range(self.h)]
        self.history = []          # [[x,y,sym], ...] theo thứ tự nước đi
        self.game_no = 0
        self.games_started = 0
        self.games_finished = 0
        self.wins = 0
        self.losses = 0
        self.draws = 0
        self.engine_game_no = -1
        self.engine_synced = False

        self.responses = defaultdict(deque)
        self.pending_move = None   # dict(x,y,sym,pos,ts,ok)
        self.scheduled_play = None # dict(x,y,sym,pos,send_at,dt,reason)
        self.banned_cells = set()
        self.moved_this_turn = False
        self.next_move_at = None
        self.ready_at = None
        self.ready_sent = False
        self.last_ready_at = 0.0
        self.last_table_req_at = 0.0
        self.request_table_at = None
        self.stop_at = None
        self.stop_flag = False

        # Chat bàn kiểu người: chỉ gửi ít và ngẫu nhiên; không ảnh hưởng nước đi.
        self.chat_enabled = True
        self.chat_sent_count = 0
        self.last_chat_at = 0.0
        self.last_chat_game = -1
        self.next_chat_at = None
        self.pending_chat_text = None
        self.chat_texts = [
            "chúc ván vui vẻ",
            "gg",
            "xin chào",
            "chơi hay",
            "chúc may mắn",
            "giao lưu vui nhé",
        ]
        self.chat_win_texts = ["gg, hay ván", "ván đẹp, cảm ơn nha", "chúc may mắn ván sau"]
        self.chat_lose_texts = ["gg", "hay quá, chúc may mắn", "cảm ơn, ván sau tiếp"]

        self.last_ping = 0.0
        self.last_rx = time.time()
        self.last_status_log = 0.0
        self._last_w = 15
        self._last_h = 19

    # ------------------------- websocket helpers -------------------------
    def send(self, cmd, payload=b""):
        data = make_frame(cmd, payload)
        if self.verbose_frames:
            log(f"TX {cmd} {CMD.get(cmd, '')} len={len(data)}")
        self.ws.send(data)

    def _recv_one(self, timeout):
        try:
            data = self.ws.recv(timeout=timeout)
        except TimeoutError:
            return False
        self.last_rx = time.time()
        if isinstance(data, str):
            return True
        if not data or len(data) < 2:
            return True
        self._handle_frame(data)
        return True

    def pump(self, duration=0.0, ready_pred=None):
        """Nhận frame trong tối đa duration giây (hoặc tới khi ready_pred())."""
        end = time.time() + max(0.0, duration)
        while True:
            self._timers()
            if ready_pred is not None and ready_pred():
                return True
            remain = end - time.time()
            if remain <= 0 and duration > 0:
                return False
            if duration <= 0 and ready_pred is None:
                return False
            got = self._recv_one(min(0.1, max(0.01, remain)) if duration > 0 else 0.1)
            if ready_pred is None and not got:
                return False
            if ready_pred is not None and ready_pred():
                return True

    def wait_for(self, pred, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            self._pump_once(0.1)
        return pred()

    def _pump_once(self, timeout):
        self._timers()
        self._recv_one(timeout)
        self._timers()

    # ------------------------- timers -------------------------
    def _schedule_ready(self, delay):
        self.ready_at = time.time() + delay

    def _timers(self):
        now = time.time()
        # keepalive app-level ~10s
        if self.ws is not None and now - self.last_ping >= 10.0:
            self.last_ping = now
            try:
                self.send(301)
            except Exception:
                pass
        # ready định kỳ khi đang ở bàn và chưa đánh
        if self.at_table and not self.playing:
            if self.ready_at is not None and now >= self.ready_at:
                self._send_ready("hẹn giờ")
                self.ready_at = None
            elif now - self.last_ready_at > 20.0:
                self._send_ready("định kỳ 20s")
        # xin lại TABLE_DATA khi cần
        if self.request_table_at is not None and now >= self.request_table_at:
            self.request_table_at = None
            self.request_table()
        # gửi nước đã hẹn giờ (delay nước thắng/thua hoặc giữ tối thiểu >= 2s)
        if self.scheduled_play is not None and now >= self.scheduled_play["send_at"]:
            sp = self.scheduled_play
            self.scheduled_play = None
            if (self.playing and self.my_slot is not None
                    and self.turn_slot == self.my_slot and self.pending_move is None):
                self._commit_and_send_play(sp["x"], sp["y"], sp["sym"], sp["pos"], sp["dt"])
        # đến lượt ta → tính nước
        if self.next_move_at is not None and now >= self.next_move_at:
            self.next_move_at = None
            if (self.playing and self.my_slot is not None
                    and self.turn_slot == self.my_slot and self.scheduled_play is None):
                self._do_move()
        # watchdog nước đã gửi nhưng không có echo
        if self.pending_move is not None and not self.pending_move["ok"]:
            if now - self.pending_move["ts"] > 5.0:
                log("✗ Không thấy MOVE echo sau 5s — hoàn tác nước và thử lại")
                pm = self.pending_move
                x, y, sym = pm["x"], pm["y"], pm["sym"]
                self.banned_cells.add((x, y))
                if 0 <= y < self.h and 0 <= x < self.w and self.grid[y][x] == sym:
                    self.grid[y][x] = -1
                    if self.history and self.history[-1][0] == x and self.history[-1][1] == y:
                        self.history.pop()
                self.pending_move = None
                if self.playing and self.turn_slot == self.my_slot:
                    delay = max(0.2, random.uniform(self.move_delay_min, self.move_delay_max))
                    self.next_move_at = now + delay
        if self.stop_at is not None and now >= self.stop_at:
            self.stop_flag = True

        # Gửi chat chào đối thủ sau khi player_entered.
        if self.next_chat_at is not None and now >= self.next_chat_at:
            self.next_chat_at = None
            text = getattr(self, "pending_chat_text", None)
            self.pending_chat_text = None
            if text:
                self.send_table_chat(text)
            else:
                text_chao = random.choice(["xin chào", "chúc ván vui vẻ", "chúc may mắn"])
                self.send_table_chat(text_chao)
                # 70% probability gửi kèm emoji chào
                if random.random() < 0.7:
                    self.send_emotion(random.randint(1, 5))  # Emoji vui vẻ/chào

        # Chat thỉnh thoảng khi chờ ván mới; khoảng cách tối thiểu 75 giây.
        if (self.chat_enabled and self.at_table and not self.playing
                and self.my_slot is not None and now - self.last_chat_at >= 75.0
                and self.game_no > 0 and random.random() < 0.12):
            text = random.choice(["giao lưu vui nhé", "chúc may mắn ván sau", "xin chào"])
            self.send_table_chat(text)
            # 40% probability gửi kèm emoji random
            if random.random() < 0.4:
                self.send_emotion(random.randint(1, 10))

    def send_table_chat(self, text):
        """Gửi chat kênh bàn bằng BROADCAST (311), đúng payload p_string của app."""
        text = (text or "").strip()[:200]
        if not text or not self.chat_enabled or not self.at_table:
            return False
        now = time.time()
        if now - self.last_chat_at < 45.0:
            return False
        self.send(311, p_string(text))
        self.last_chat_at = now
        self.chat_sent_count += 1
        log(f"→ CHAT bàn: {text!r}")
        return True

    def send_emotion(self, index):
        """Gửi biểu cảm bàn bằng EXPRESS_EMOTION (341), index 1..10."""
        if not self.chat_enabled or not self.at_table or not (1 <= int(index) <= 10):
            return False
        if time.time() - self.last_chat_at < 12.0:
            return False
        self.send(341, p_u8(int(index)))
        self.last_chat_at = time.time()
        log(f"→ EMOTION {int(index)}")
        return True

    def _send_ready(self, reason):
        if not self.at_table:
            return
        self.ready_sent = True
        self.last_ready_at = time.time()
        log(f"→ SET_READY ({reason})")
        self.send(434)

    def request_table(self):
        self.last_table_req_at = time.time()
        self.send(433, p_ascii(""))

    # ------------------------- incoming frame -------------------------
    def _handle_frame(self, data):
        if len(data) < 2:
            return
        cmd = struct.unpack(">H", data[:2])[0]
        payload = data[2:]
        if cmd == 301:
            self.send(300)
            return
        if cmd == 300:
            return
        if cmd in RESPONSE_CMDS:
            self._handle_response(cmd, payload)
            return
        try:
            self._handle_push(cmd, payload)
        except Exception as e:
            log(f"[rx] {CMD.get(cmd, cmd)} parse lỗi: {e} data={payload.hex()[:160]}")

    def _handle_response(self, cmd, payload):
        r = Reader(payload)
        try:
            st = r.i8()
        except Exception:
            return
        if st != 0:
            msg = ""
            try:
                if r.rem() >= 2:
                    msg = r.string()
            except Exception:
                msg = payload[1:].decode("latin-1", "replace")
            log(f"[rx] {CMD.get(cmd, cmd)} STATUS={st} msg={msg!r}")
            if cmd == 502 and self.pending_move is not None:
                pm = self.pending_move
                self.pending_move = None
                x, y, sym = pm["x"], pm["y"], pm["sym"]
                self.banned_cells.add((x, y))
                if 0 <= y < self.h and 0 <= x < self.w and self.grid[y][x] == sym:
                    self.grid[y][x] = -1
                    if self.history and self.history[-1][0] == x and self.history[-1][1] == y:
                        self.history.pop()
                log(f"[ai] PLAY bị từ chối ({x},{y}) — hoàn tác, thử nước khác")
                if self.playing and self.turn_slot == self.my_slot:
                    delay = max(0.2, random.uniform(self.move_delay_min, self.move_delay_max))
                    self.next_move_at = time.time() + delay
            self.responses[cmd].append((st, None, msg))
            return
        try:
            if cmd == 601:
                self.pid = r.i64()
                log(f"✓ LOGIN_EX OK pid={self.pid} nick={self.user}")
                self.responses[601].append((0, self.pid, None))
            elif cmd == 604:
                nick = r.ascii()
                fullname = r.string()
                avatar = r.ascii()
                male = r.u8()
                chip = r.i64()
                star = r.i64()
                chip_hold = r.i64()
                star_hold = r.i64()
                self.balance = chip
                self.my_name = fullname
                log(f"✓ PROFILE nick={nick!r} name={fullname!r} chip={chip} star={star} hold={chip_hold}")
                self.responses[604].append((0, chip, None))
            elif cmd == 413:
                n = r.u8()
                bets = []
                for _ in range(n):
                    if r.rem() < 4:
                        break
                    bets.append(r.i32())
                log(f"✓ LIST_BET_AMT: " + ", ".join(f"{i}={v}" for i, v in enumerate(bets)))
                self.responses[413].append((0, bets, None))
            elif cmd == 435:
                self.room_entered = True
                log("✓ ENTER_PATH_PLACE Lobby.caro.0 OK")
                self.responses[435].append((0, None, None))
            elif cmd == 405:
                table_id = r.ascii()
                entrance = r.i32() if r.rem() >= 4 else None
                self.table_id = table_id
                self.at_table = True
                log(f"✓ CREATE_RULE OK tableId={table_id} entrance={entrance}")
                self.responses[405].append((0, (table_id, entrance), None))
            elif cmd == 433:
                td = self.parse_table(r)
                self.responses[433].append((0, td, None))
            elif cmd == 434:
                log("✓ SET_READY OK")
                self.responses[434].append((0, None, None))
            elif cmd == 502:
                st_msg = "OK"
                log(f"✓ PLAY OK")
                if self.pending_move is not None:
                    self.pending_move["ok"] = True
                self.responses[502].append((0, None, None))
            elif cmd == 314:
                log("✓ SET_CLIENT_MODE OK")
                self.responses[314].append((0, None, None))
            elif cmd == 409:
                log("✓ SET_TABLE_PASSWORD OK")
                self.responses[409].append((0, None, None))
            else:
                log(f"[rx] {CMD.get(cmd, cmd)} OK len={len(payload)}")
                self.responses[cmd].append((0, None, None))
        except Exception as e:
            log(f"[rx] {CMD.get(cmd, cmd)} parse lỗi: {e} data={payload.hex()[:160]}")

    def _handle_push(self, cmd, payload):
        r = Reader(payload)
        if cmd == 420:  # SET_TURN
            sid = r.i8()
            if sid == -2:
                tt = r.i16() if r.rem() >= 2 else 0
                log(f"[turn] countdown {tt}s → ready")
                # sẵn sàng ngay khi server đếm ngược
                self._send_ready("countdown")
                return
            tt = r.i16() if r.rem() >= 2 else 0
            remain = r.i16() if r.rem() >= 2 else 0
            self.turn_slot = sid
            if sid < 0:
                log(f"[turn] sid={sid} timeout={tt}s remain={remain}s")
                self.next_move_at = None
                self.scheduled_play = None
                return
            mine = (sid == self.my_slot)
            log(f"[turn] sid={sid} timeout={tt}s remain={remain}s mine={mine}")
            if self.playing and sid == self.my_slot:
                # chờ MOVE (quân mở màn / nước đối thủ) tới trước khi tính
                self.moved_this_turn = False
                self.banned_cells = set()
                if self.pending_move is None and self.scheduled_play is None:
                    delay = random.uniform(self.move_delay_min, self.move_delay_max)
                    if delay > 0.05:
                        log(f"[timing] chờ {delay:.1f}s trước khi đi nước")
                    self.next_move_at = time.time() + delay
            elif self.playing:
                self.next_move_at = None
                self.scheduled_play = None
            return

        if cmd == 417:  # START_MATCH
            pc = r.u8()
            for _ in range(pc):
                r.i8()
                r.i32()
            w = r.u8()
            h = r.u8()
            last = r.i16()
            rle = r.read_bytes()
            self.w, self.h = w, h
            self.grid, self.history = decode_rle(rle, w, h)
            self.playing = True
            self.games_started += 1
            self.game_no += 1
            self.engine_game_no = -1
            self.engine_synced = False
            self.turn_slot = None
            self.pending_move = None
            self.scheduled_play = None
            self.moved_this_turn = False
            self.next_move_at = None
            self.banned_cells = set()
            self.ready_sent = False
            self.ready_at = None
            self.at_table = True
            self.stop_at = None
            log(f"▶ START_MATCH {w}x{h} gameNo={self.game_no} slot={self.my_slot} "
                f"sym={self.my_symbol} rle={rle.hex()[:80]} last={last}")
            # xin TABLE_DATA để đồng bộ slot/balance (không tự đi từ 433)
            self.request_table_at = time.time() + 0.2
            return

        if cmd == 529:  # MOVE (broadcast)
            pos = r.i16()
            sym = r.i8()
            y, x = divmod(pos, self.w)
            if not (0 <= x < self.w and 0 <= y < self.h):
                log(f"[move] ngoài bàn pos={pos}")
                return
            is_echo = (self.pending_move is not None
                       and self.pending_move["x"] == x
                       and self.pending_move["y"] == y)
            if self.grid[y][x] == -1:
                self.grid[y][x] = sym
                self.history.append([x, y, sym])
            elif self.grid[y][x] != sym:
                log(f"[move] cảnh báo ô ({x},{y}) đang {self.grid[y][x]} ≠ {sym}")
                self.grid[y][x] = sym
            if is_echo:
                self.pending_move["ok"] = True
                self.pending_move = None
                self.moved_this_turn = True
                log(f"[move] ({x},{y}) sym={sym} [echo của ta] stones={len(self.history)}")
            else:
                log(f"[move] ({x},{y}) sym={sym} stones={len(self.history)}")
            return

        if cmd == 418:  # GAMEOVER
            cnt = r.u8()
            entries = []
            for _ in range(cnt):
                esid = r.i8()
                res = r.i8()
                amt = r.i64()
                entries.append((esid, res, amt))
            msg = r.string() if r.rem() >= 2 else ""
            tail = r.i64() if r.rem() >= 8 else 0
            self.playing = False
            self.turn_slot = None
            self.pending_move = None
            self.scheduled_play = None
            self.next_move_at = None
            self.moved_this_turn = False
            self.games_finished += 1
            mine = next((e for e in entries if e[0] == self.my_slot), None)
            if mine:
                amt = mine[2]
                if amt > 0:
                    result = "THẮNG"
                    self.wins += 1
                elif amt == 0:
                    result = "HÒA"
                    self.draws += 1
                else:
                    result = "THUA"
                    self.losses += 1
            else:
                result = "?"
            log(f"■ GAMEOVER {result} entries={entries} msg={msg!r} balance={self.balance}")
            if self.last_chat_game != self.game_no:
                self.last_chat_game = self.game_no
                delay = random.uniform(1.5, 3.5)
                texts = (self.chat_win_texts if result == "THẮNG"
                         else self.chat_lose_texts if result == "THUA"
                         else ["gg", "cảm ơn ván đấu"])
                text = random.choice(texts)
                self.next_chat_at = time.time() + delay
                # Lưu nội dung CHAT để timer gửi đúng sau delay.
                self.pending_chat_text = text
                # Gửi emoji theo kết quả ván (ngay lập tức, trước khi chat text)
                if result == "THẮNG":
                    # Emoji ăn mừng (6-8)
                    self.send_emotion(random.randint(6, 8))
                elif result == "THUA":
                    # Emoji buồn/xin lỗi (9)
                    self.send_emotion(9)
            if self.once or (self.max_games and self.games_finished >= self.max_games):
                # chờ nhận BALANCE_CHANGED/433 rồi thoát
                self.request_table_at = time.time() + 0.2
                self.stop_at = time.time() + 2.5
            else:
                self.request_table_at = time.time() + 0.5
                self._schedule_ready(2.5)
            return

        if cmd == 431:  # BALANCE_CHANGED
            flag = r.i8()
            chip = r.i64() if r.rem() >= 8 else None
            star = r.i64() if r.rem() >= 8 else None
            extra1 = r.i64() if r.rem() >= 8 else None
            extra2 = r.i64() if r.rem() >= 8 else None
            if flag in (-1, 0) and chip is not None:
                old = self.balance
                self.balance = chip
                if old != chip:
                    log(f"[balance] {old} → {chip} xu (flag={flag})")
                else:
                    log(f"[balance] {chip} xu (flag={flag})")
            else:
                log(f"[balance] người khác flag={flag} chip={chip}")
            return

        if cmd == 406:  # PLAYER_ENTERED
            slot = r.i8()
            pid = r.i64()
            fullname = r.string()
            chip = r.i64()
            score = r.i64()
            avatar = r.ascii()
            aid = r.i32()
            level = r.i32()
            online = r.u8()
            star = r.i64()
            log(f"[player_entered] slot={slot} pid={pid} name={fullname!r} chip={chip} level={level}")
            if 0 <= slot < 4 and pid != self.pid and not self.playing:
                if random.random() < 0.65:
                    self.next_chat_at = time.time() + random.uniform(2.0, 5.0)
            if pid == self.pid and 0 <= slot < 4:
                # slot >= 4 là danh sách người trong bàn/phòng, không phải ghế ngồi
                self.my_slot = slot
                self.my_symbol = slot if slot in (0, 1) else None
                if chip > 0:
                    self.balance = chip
            if self.at_table and not self.playing:
                self.request_table_at = time.time() + 0.2
                if not self.ready_sent:
                    self._schedule_ready(1.0)
            return

        if cmd == 407:  # PLAYER_EXITED
            slot = r.i8()
            pid = r.i64() if r.rem() >= 8 else 0
            log(f"[player_exited] slot={slot} pid={pid} playing={self.playing}")
            if not self.playing and self.at_table:
                self.request_table_at = time.time() + 0.3
                self._schedule_ready(1.5)
            return

        if cmd == 416:  # SLOT_IN_TABLE_CHANGED
            fullname = r.string()
            slot = r.i8()
            chip = r.i64()
            score = r.i64()
            level = r.i8()
            aid = r.i16()
            avatar = r.ascii()
            male = r.u8()
            owner = r.u8()
            pid = r.i64()
            star = r.i64()
            log(f"[slot_changed] slot={slot} pid={pid} name={fullname!r} chip={chip} owner={owner}")
            if pid == self.pid:
                self.my_slot = slot
                self.my_symbol = slot if slot in (0, 1) else None
                self.my_name = fullname or self.my_name
                if chip > 0:
                    self.balance = chip
            if self.at_table and not self.playing:
                self.request_table_at = time.time() + 0.2
            return

        if cmd == 432:  # OWNER_CHANGED
            owner_slot = r.i8()
            log(f"[owner_changed] ownerSlot={owner_slot}")
            return

        if cmd == 419:  # ENTER_STATE
            state_id = r.i8()
            log(f"[state] enterState id={state_id}")
            return

        if cmd == 415:  # TABLE_IN_ROOM_CHANGED
            log(f"[room] TABLE_IN_ROOM_CHANGED len={len(payload)}")
            return

        if cmd == 421:  # SET_PLAYER_STATUS
            slot = r.i8()
            status = r.ascii()
            log(f"[player_status] slot={slot} status={status!r}")
            return

        if cmd == 422:  # SET_PLAYER_POINT
            slot = r.i8()
            point = r.i32()
            log(f"[point] slot={slot} point={point}")
            return

        if cmd == 436:  # SCORE_CHANGED
            log(f"[score_changed] len={len(payload)}")
            return

        if cmd == 303:  # ALERT
            try:
                msg = r.string()
            except Exception:
                msg = payload.hex()
            log(f"[alert] {msg!r}")
            return

        if cmd == 311:  # BROADCAST
            rr = Reader(payload)
            try:
                s1 = rr.string()
                s2 = rr.string() if rr.rem() >= 2 else ""
                text = s2 or s1
                log(f"[chat] {text!r}")
            except Exception:
                log(f"[broadcast] len={len(payload)} hex={payload[:80].hex()}")
            return

        # push lạ khác
        log(f"[rx] push {cmd} {CMD.get(cmd, '')} len={len(payload)} hex={payload[:60].hex()}")

    # ------------------------- parse 433 -------------------------
    def parse_table(self, r):
        td = {}
        try:
            nstates = r.u8()
            states = []
            for _ in range(nstates):
                sid = r.i8()
                code = r.ascii()
                mode = r.u8()
                nc = r.u8()
                cmds = []
                for _ in range(nc):
                    pos = r.i8()
                    ccode = r.ascii()
                    cname = r.string()
                    fr = r.u8()
                    tc = r.u8()
                    cmds.append((pos, ccode, cname, fr, tc))
                states.append((sid, code, mode, cmds))
            td["states"] = states
            td["begin_state"] = r.i8()
            slot = r.i8()
            playing = r.u8() == 1
            np = r.u8()
            players = []
            bal = None
            for _ in range(np):
                psid = r.i8()
                pid = r.i64()
                name = r.string()
                aid = r.u16()
                avatar = r.ascii()
                male = r.i8()
                v1 = r.i64()
                v2 = r.i64()
                v3 = r.i64()
                u1 = r.u8()
                u2 = r.u8()
                players.append(dict(slot=psid, pid=pid, name=name, aid=aid, avatar=avatar,
                                    male=male, chip=v1, star=v2, score=v3, level=u1, owner=u2))
                if psid == slot and v1 > 0:
                    bal = v1
                if pid == self.pid:
                    self.my_name = name
            td["players"] = players
            cur = r.i8()
            tt = r.i16()
            mt = r.i16()
            state_id = r.u8()
            mc = r.u8()
            points = []
            for _ in range(mc):
                points.append((r.i8(), r.i32()))
            w = r.u8()
            h = r.u8()
            last = r.i16()
            rle = r.read_bytes()
            extra1 = r.u8() if r.rem() >= 1 else 0
            extra2 = r.u8() if r.rem() >= 1 else 0
            attrs = {}
            if r.rem() >= 1:
                ac = r.u8()
                for _ in range(ac):
                    if r.rem() < 1:
                        break
                    k = r.ascii()
                    v = r.string() if r.rem() >= 2 else ""
                    attrs[k] = v
            td.update(dict(slot=slot, playing=playing, players=players, cur=cur,
                           turn_time=tt, match_time=mt, state_id=state_id, points=points,
                           w=w, h=h, last=last, rle=rle, attrs=attrs))
            # cập nhật state
            self.my_slot = slot
            self.my_symbol = slot if slot in (0, 1) else None
            if bal is not None:
                self.balance = bal
            self.playing = playing
            if playing:
                self.w, self.h = w, h
                grid_new, stones = decode_rle(rle, w, h)
                if len(stones) > len(self.history):
                    self.grid, self.history = grid_new, stones
                    self.engine_synced = False
                    if self.engine is not None:
                        try:
                            self.engine._synced = False
                        except Exception:
                            pass
                else:
                    # đồng bộ các ô đã có mà không phá thứ tự history
                    for (sx, sy, sym) in stones:
                        if self.grid[sy][sx] == -1:
                            self.grid[sy][sx] = sym
                            self.history.append([sx, sy, sym])
            log(f"[table] slot={slot} sym={self.my_symbol} playing={playing} turn={cur} "
                f"bal={self.balance} stones={len(self.history)} "
                f"w={w} h={h} attrs={attrs}")
        except Exception as e:
            log(f"[table] parse lỗi: {e}")
        return td

    # ------------------------- game actions -------------------------
    def _commit_and_send_play(self, x, y, sym, pos, dt):
        # đặt cục bộ trước để echo về không bị trùng
        self.grid[y][x] = sym
        self.history.append([x, y, sym])
        self.pending_move = dict(x=x, y=y, sym=sym, pos=pos, ts=time.time(), ok=False)
        log(f"[ai] PLAY ({x},{y}) pos={pos} sym={sym} stones={len(self.history)} ({dt}ms)")
        self.send(502, p_i16(pos))

    def _do_move(self):
        if not self.playing or self.my_slot is None or self.my_symbol is None:
            return
        if self.turn_slot != self.my_slot:
            return
        if self.pending_move is not None or self.scheduled_play is not None:
            return
        # khởi động/reset engine theo ván
        if self.engine is None:
            log("[ai] thiếu engine")
            return
        if self.engine_game_no != self.game_no:
            if hasattr(self.engine, "set_board_size"):
                self.engine.set_board_size(self.w, self.h)
            ok = self.engine.start_game(my_symbol=self.my_symbol)
            ename = type(self.engine).__name__
            log(f"[ai] {ename} start_game gameNo={self.game_no} sym={self.my_symbol} ok={ok}")
            self.engine_game_no = self.game_no
            self.engine_synced = True
            self.banned_cells = set()
            if not ok:
                log("[ai] start_game lỗi")
                return
        turn_ms = random.randint(self.timeout_turn_min, self.timeout_turn_max)
        t0 = time.time()
        mv = self.engine.get_move(self.history, self.my_symbol, timeout_turn=turn_ms)
        dt = int((time.time() - t0) * 1000)
        if not mv or len(mv) < 2:
            log(f"[ai] không tính được nước ({dt}ms)")
            delay = max(0.2, random.uniform(self.move_delay_min, self.move_delay_max))
            self.next_move_at = time.time() + delay
            return
        x, y = int(mv[0]), int(mv[1])
        if (x, y) in self.banned_cells or not (0 <= x < self.w and 0 <= y < self.h) \
                or self.grid[y][x] != -1:
            log(f"[ai] nước ({x},{y}) không hợp lệ/bị cấm — tìm ô thay thế")
            alt = self._fallback_move()
            if not alt:
                delay = max(0.2, random.uniform(self.move_delay_min, self.move_delay_max))
                self.next_move_at = time.time() + delay
                return
            x, y = alt
        sym = self.my_symbol
        pos = y * self.w + x
        dt_sec = dt / 1000.0
        is_terminal = bool(getattr(self.engine, "last_is_terminal", False))
        extra_delay = 0.0
        reason = ""
        if is_terminal and self.win_loss_delay > 0:
            extra_delay = self.win_loss_delay
            reason = "nước thắng/thua"
        elif self.min_move_seconds > 0 and dt_sec < self.min_move_seconds:
            extra_delay = self.min_move_seconds - dt_sec
            reason = "engine trả nhanh"

        if extra_delay > 0.05:
            msg_hint = getattr(self.engine, "last_message", "")
            log(f"[timing] {reason} ({dt}ms) — delay {extra_delay:.2f}s trước khi PLAY ({x},{y}) {msg_hint}".rstrip())
            self.scheduled_play = dict(
                x=x, y=y, sym=sym, pos=pos,
                send_at=time.time() + extra_delay, dt=dt, reason=reason,
            )
            return
        self._commit_and_send_play(x, y, sym, pos, dt)

    def _fallback_move(self):
        # ưu tiên gần quân gần nhất
        if self.history:
            lx, ly, _ = self.history[-1]
            for rad in range(1, 4):
                for dy in range(-rad, rad + 1):
                    for dx in range(-rad, rad + 1):
                        x, y = lx + dx, ly + dy
                        if 0 <= x < self.w and 0 <= y < self.h \
                                and self.grid[y][x] == -1 and (x, y) not in self.banned_cells:
                            return (x, y)
        cx, cy = self.w // 2, self.h // 2
        for dy in range(self.h):
            for dx in range(self.w):
                x = (cx + (dx if dy % 2 == 0 else -dx)) % self.w
                y = (cy + dy) % self.h
                if self.grid[y][x] == -1 and (x, y) not in self.banned_cells:
                    return (x, y)
        return None

    # ------------------------- startup / loop -------------------------
    def login_frame(self):
        p = (p_ascii("gamevh-5.0.3") + p_ascii("vi") + p_u8(0)
             + p_ascii(self.user) + p_string(self.password)
             + p_u8(1) + p_ascii("PS_VH") + p_ascii(self.imei)
             + p_ascii("430") + p_ascii(""))
        return make_frame(601, p)

    def connect(self):
        # legacy=True: giữ kết nối trực tiếp (không dùng context manager) cho vòng lặp dài
        self.ws = connect(WS_URL, additional_headers={"User-Agent": USER_AGENT},
                          open_timeout=10, close_timeout=2, legacy=True)
        log(f"● WS connected {WS_URL}")
        self.ws.send(self.login_frame())
        if not self.wait_for(lambda: bool(self.responses[601]), 10):
            raise RuntimeError("LOGIN_EX timeout")
        st, pid, msg = self.responses[601].popleft()
        if st != 0:
            raise FatalError(f"LOGIN_EX thất bại status={st} msg={msg!r}")
        # profile để lấy balance ban đầu
        self.send(604, p_i64(self.pid) + p_u8(0) + p_ascii(""))
        self.wait_for(lambda: bool(self.responses[604]), 5)
        if self.responses[604]:
            self.responses[604].popleft()
        # vào phòng caro
        self.enter_room()

    def enter_room(self):
        self.room_entered = False
        self.responses[435].clear()
        log("→ ENTER_PATH_PLACE Lobby.caro.0")
        self.send(435, p_ascii("Lobby.caro.0") + p_string("") + p_u8(0))
        if not self.wait_for(lambda: bool(self.responses[435]), 8):
            log("⚠ không nhận response 435 — vẫn thử tiếp")
        else:
            self.responses[435].popleft()
        # lấy ladder cược (không bắt buộc)
        self.send(413, p_ascii("caro"))
        self.wait_for(lambda: bool(self.responses[413]), 3)
        if self.responses[413]:
            self.responses[413].popleft()

    def create_table(self):
        amount = BET_LADDER[self.bet_id] if 0 <= self.bet_id < len(BET_LADDER) else None
        if amount is None:
            raise RuntimeError(f"bet_id={self.bet_id} ngoài ladder")
        if self.balance is not None and self.balance < amount:
            raise InsufficientBalance(f"balance {self.balance} < cược {amount}")
        attrs = []
        if self.table_name:
            attrs.append(("formattedName", self.table_name))
        if self.table_password:
            attrs.append(("password", self.table_password))
        payload = p_u8(self.bet_id) + p_u8(len(attrs))
        for k, v in attrs:
            payload += p_ascii(k) + p_string(v)
        log(f"→ CREATE_RULE betId={self.bet_id} ({amount} xu)")
        self.send(405, payload)
        if not self.wait_for(lambda: bool(self.responses[405]), 15):
            raise RuntimeError("CREATE_RULE timeout")
        st, data, msg = self.responses[405].popleft()
        if st != 0:
            raise RuntimeError(f"CREATE_RULE lỗi status={st} msg={msg!r}")
        table_id, entrance = data
        log(f"✓ Bàn đã tạo tableId={table_id} cược={amount} xu — chờ đối thủ")
        # đồng bộ bàn + xin sẵn sàng
        self.request_table()
        self._schedule_ready(2.5)

    def join_existing_table(self):
        tid = str(self.join_table)
        log(f"→ JOIN bàn {tid} (ENTER_CHILD_PLACE 402)")
        self.responses[402].clear()
        self.send(402, p_ascii(tid) + p_string(self.table_password) + p_u8(0))
        if not self.wait_for(lambda: bool(self.responses[402]), 12):
            raise RuntimeError("JOIN timeout")
        st, _, msg = self.responses[402].popleft()
        if st != 0:
            raise RuntimeError(f"JOIN lỗi status={st} msg={msg!r}")
        log(f"✓ JOIN bàn {tid} OK")
        # chuyển mode ngồi chơi
        self.send(314, p_u8(1))
        self.wait_for(lambda: bool(self.responses[314]), 5)
        if self.responses[314]:
            self.responses[314].popleft()
        self.at_table = True
        self.request_table()
        self._schedule_ready(1.5)

    def run(self):
        self.connect()
        if self.join_table:
            self.join_existing_table()
        else:
            self.create_table()
        log("● Bắt đầu vòng lặp chính")
        while not self.stop_flag:
            self._pump_once(0.1)
            now = time.time()
            if now - self.last_status_log >= 30.0:
                self.last_status_log = now
                log(f"[status] balance={self.balance} table={self.table_id} "
                    f"slot={self.my_slot} playing={self.playing} turn={self.turn_slot} "
                    f"games={self.games_started}/{self.games_finished} stones={len(self.history)}")
        log(f"● Kết thúc — ván={self.games_started} thắng={self.wins} "
            f"thua={self.losses} hòa={self.draws} balance={self.balance}")

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description="Native GameVH Caro bot + Embryo")
    ap.add_argument("--user", default=os.environ.get("GVH_USER", ""))
    ap.add_argument("--pass", dest="password", default=os.environ.get("GVH_PASS", ""))
    ap.add_argument("--bet-id", type=int, default=7, help="7 = 4000 xu (mặc định), 8 = 10000 xu")
    ap.add_argument("--name", default="")
    ap.add_argument("--imei", default=os.environ.get("GVH_IMEI", os.environ.get("GAMEVH_DEVICE_ID", DEFAULT_IMEI)),
                    help="IMEI/device id (mặc định 'auto' = tạo ngẫu nhiên mỗi lần chạy)")
    ap.add_argument("--max-games", type=int, default=0, help="0 = không giới hạn")
    ap.add_argument("--once", action="store_true", help="thoát sau ván đầu tiên")
    ap.add_argument("--join-table", default=None, help="vào bàn có sẵn thay vì tạo")
    ap.add_argument("--password", dest="old_password", help=argparse.SUPPRESS)
    ap.add_argument("--table-password", default="")
    ap.add_argument("--engine", choices=["embryo", "alphagomoku"],
                    default=os.environ.get("GVH_ENGINE", "embryo"),
                    help="chọn engine: embryo (mặc định) hoặc alphagomoku")
    ap.add_argument("--ag-rule", type=int, default=int(os.environ.get("AG_RULE", "8")),
                    help="luật AlphaGomoku (8 = CARO6 mặc định, 9 = CARO5)")
    ap.add_argument("--timeout-turn", type=int, default=None, help="cố định timeout mỗi nước (ms); mặc định random 3000-5000")
    ap.add_argument("--timeout-turn-min", type=int, default=3000, help="timeout tối thiểu mỗi nước (ms)")
    ap.add_argument("--timeout-turn-max", type=int, default=5000, help="timeout tối đa mỗi nước (ms)")
    ap.add_argument("--move-delay-min", type=float, default=0.0, help="chờ tối thiểu trước khi đi nước (giây)")
    ap.add_argument("--move-delay-max", type=float, default=0.0, help="chờ tối đa trước khi đi nước (giây)")
    ap.add_argument("--min-move-seconds", type=float, default=2.0, help="thời gian tối thiểu cho mỗi nước đi (giây)")
    ap.add_argument("--win-loss-delay", type=float, default=2.0, help="delay thêm khi engine tìm ra nước thắng/thua (giây)")
    ap.add_argument("--verbose-frames", action="store_true")
    ap.add_argument("--chat", action="store_true", help="cho phép bot gửi chat/biểu cảm ít ẩn")
    ap.add_argument("--no-chat", action="store_true", help="tắt hoàn toàn chat/biểu cảm")
    args = ap.parse_args()
    if args.old_password:
        args.password = args.old_password

    if not args.user or not args.password:
        log("✗ Thiếu tài khoản (--user/--pass hoặc biến môi trường GVH_USER/GVH_PASS)")
        return 3

    resolved_imei = resolve_imei(args.imei)
    if args.timeout_turn is not None:
        tmin = tmax = max(200, int(args.timeout_turn))
    else:
        tmin = max(200, int(args.timeout_turn_min))
        tmax = max(tmin, int(args.timeout_turn_max))

    if args.engine == "alphagomoku":
        engine = AlphaGomokuEngine(timeout_turn=tmax, rule=args.ag_rule, warmup=True)
        if not engine.binary:
            log("✗ Không tìm thấy binary pbrain-AlphaGomoku (hoặc qemu-x86_64)")
            return 2
        log(f"[ag] binary={engine.binary} rule={args.ag_rule} timeout_turn={tmin}..{tmax}ms move_delay={args.move_delay_min}..{args.move_delay_max}s")
    else:
        engine = EmbryoEngine(timeout_turn=tmax)
        if not engine.binary:
            log("✗ Không tìm thấy binary pbrain-embryo")
            return 2
        log(f"[embryo] binary={engine.binary} timeout_turn={tmin}..{tmax}ms move_delay={args.move_delay_min}..{args.move_delay_max}s")
    log(f"[device] imei/device_id={resolved_imei}")
    bot = NativeCaroBot(
        user=args.user, password=args.password, bet_id=args.bet_id,
        table_name=args.name, imei=resolved_imei, engine=engine,
        max_games=args.max_games, join_table=args.join_table,
        table_password=args.table_password, once=args.once,
        verbose_frames=args.verbose_frames,
        move_delay_min=args.move_delay_min,
        move_delay_max=args.move_delay_max,
        timeout_turn_min=tmin,
        timeout_turn_max=tmax,
        min_move_seconds=args.min_move_seconds,
        win_loss_delay=args.win_loss_delay,
    )
    bot.chat_enabled = bool(args.chat) and not args.no_chat
    if bot.chat_enabled:
        log("[chat] đã bật: chat bàn nhẹ, tối đa khoảng 45 giây/lần")
    else:
        log("[chat] đang tắt")
    try:
        bot.run()
    except KeyboardInterrupt:
        log("nhận Ctrl-C — dừng")
    except FatalError as e:
        log(f"✗ LỖI NGHIÊM TRỌNG: {e}")
        return 3
    except Exception as e:
        log(f"✗ LỖI: {type(e).__name__}: {e}")
        return 1
    finally:
        try:
            engine.stop()
        except Exception:
            pass
        bot.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
