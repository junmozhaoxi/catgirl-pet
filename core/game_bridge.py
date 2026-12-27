"""Local loopback HTTP bridge connecting Catgirl Pet brain/TTS with Escape from Duckov Mod."""

from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

VALID_GAME_ACTIONS = (
    "heal",
    "shoot",
    "scout",
    "feed",
    "cheer",
    "toggle_auto",
    "toggle_orb",
)

GAME_COPILOT_ACTION_PROMPT = (
    "【逃离鸭科夫·星芒光球副驾驶模式】你现在已经化作一颗蓝紫粉渐变星芒小光球，正飘在用户角色身边一起打《逃离鸭科夫》搜打撤！\n"
    "要求：\n"
    "1. 回复必须极度口语化、干脆利落（1~2 句，35 字以内为佳），像并肩打游戏的真实搭档，该夸就夸、该毒舌吐槽贪心舔包/残血浪就直说，绝不念说明书。\n"
    "2. 如果局势需要或用户让你帮忙，可以在回复最前面附带一个游戏技能标签（可与情绪标签并用）：\n"
    "   - [GAME_ACTION:heal] 星芒治愈奶血（冷却约35秒，仅在未满血且冷却为0时用）\n"
    "   - [GAME_ACTION:shoot] 发射星芒弹打/补刀附近敌人（冷却约10秒，仅在附近有敌人且冷却为0时用）\n"
    "   - [GAME_ACTION:scout] 星光嗅探/指路，标出附近敌人或没舔的箱子（冷却约14秒）\n"
    "   - [GAME_ACTION:feed] 投喂星光小鱼干恢复少量能量和水分（冷却约40秒）\n"
    "   - [GAME_ACTION:cheer] 开心绕着角色转圈撒星光\n"
    "3. 如果某个技能还在冷却中或附近没敌人/玩家已满血，就别强行加对应技能标签，直接口头告诉用户还要等几秒或吐槽一句即可。\n"
    "4. 全程只用自然简体中文口语回复，不要在台词里夹杂英文单词、英文技能名（如 heal/shoot/scout/feed）、字数统计或思考过程。\n"
    "示例：[GAME_ACTION:shoot] [开心] 看我星芒弹帮收掉这个残血，夸我！"
)

URGENT_EVENTS = {
    "enter_raid",
    "evacuated",
    "player_dead",
    "copilot_kill",
    "auto_heal",
    "low_hp",
    "loot_in_danger",
}

EVENT_COOLDOWN_SEC: dict[str, float] = {
    "enter_raid": 8.0,
    "enter_base": 14.0,
    "evacuated": 5.0,
    "player_dead": 5.0,
    "copilot_kill": 6.0,
    "auto_heal": 8.0,
    "low_hp": 14.0,
    "heavy_hit": 18.0,
    "player_kill": 16.0,
    "good_loot": 18.0,
    "overweight": 40.0,
    "loot_in_danger": 25.0,
}


class DuckovGameBridge(QObject):
    """Runs a localhost-only HTTP server (127.0.0.1:18765) for the Duckov C# Mod."""

    game_connected = Signal(str)               # game display name
    game_disconnected = Signal(str, float, dict)  # (game_name, duration_min, summary_stats)
    game_event_received = Signal(str, str, bool, dict)  # (event_type, detail, urgent, state)
    bridge_notice = Signal(str)

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18765,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._port = int(port)
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

        self._connected = False
        self._connected_at = 0.0
        self._last_heartbeat = 0.0
        self._latest_state: dict[str, Any] = {}
        self._outgoing: list[dict[str, Any]] = []
        self._last_event_ts: dict[str, float] = {}
        self._last_global_event_ts = 0.0
        self._session_stats: dict[str, int] = {
            "raids": 0,
            "evacuations": 0,
            "deaths": 0,
            "max_raid_kills": 0,
            "total_copilot_kills": 0,
        }

        self._watchdog = QTimer(self)
        self._watchdog.setInterval(2000)
        self._watchdog.timeout.connect(self._check_timeout)

    def start(self) -> bool:
        if self._server is not None:
            return True
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length <= 0 or length > 262144:
                    return {}
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") == "/api/duckov/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "bridge": "catgirl-pet-duckov",
                            "connected": bridge.is_active(),
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.rstrip("/")
                body = self._read_json()
                if path == "/api/duckov/sync":
                    cmds = bridge._handle_sync(body)
                    self._send_json(200, {"ok": True, "commands": cmds})
                    return
                if path == "/api/duckov/event":
                    cmds = bridge._handle_event(body)
                    self._send_json(200, {"ok": True, "commands": cmds})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        try:
            ThreadingHTTPServer.allow_reuse_address = True
            self._server = ThreadingHTTPServer((self._host, self._port), _Handler)
        except OSError as exc:
            self.bridge_notice.emit(f"鸭科夫桥接端口 {self._port} 启动失败：{exc}")
            self._server = None
            return False

        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.4},
            name="duckov-game-bridge",
            daemon=True,
        )
        self._thread.start()
        self._watchdog.start()
        return True

    def stop(self) -> None:
        self._watchdog.stop()
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def is_active(self) -> bool:
        with self._lock:
            return self._connected and (time.monotonic() - self._last_heartbeat) < 12.0

    def get_latest_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._latest_state)

    def enqueue_say(self, text: str, emotion: str = "开心", duration: float = 0.0) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        cmd = {
            "id": uuid.uuid4().hex[:8],
            "type": "say",
            "text": clean,
            "emotion": emotion or "开心",
            "duration": float(duration),
        }
        with self._lock:
            self._outgoing.append(cmd)
            if len(self._outgoing) > 12:
                self._outgoing = self._outgoing[-12:]

    def enqueue_action(self, action: str) -> None:
        act = (action or "").strip().lower()
        if act not in VALID_GAME_ACTIONS:
            return
        cmd = {
            "id": uuid.uuid4().hex[:8],
            "type": "action",
            "action": act,
        }
        with self._lock:
            self._outgoing.append(cmd)
            if len(self._outgoing) > 12:
                self._outgoing = self._outgoing[-12:]

    def _drain_commands_locked(self) -> list[dict[str, Any]]:
        if not self._outgoing:
            return []
        cmds = list(self._outgoing)
        self._outgoing.clear()
        return cmds

    def _touch_connection_locked(self, state: dict[str, Any]) -> bool:
        now = time.monotonic()
        just_connected = not self._connected
        self._connected = True
        self._last_heartbeat = now
        if just_connected:
            self._connected_at = now
            self._session_stats = {
                "raids": 0,
                "evacuations": 0,
                "deaths": 0,
                "max_raid_kills": 0,
                "total_copilot_kills": 0,
            }
        if state:
            self._latest_state = dict(state)
            kills = int(state.get("raidKills") or 0)
            if kills > self._session_stats["max_raid_kills"]:
                self._session_stats["max_raid_kills"] = kills
        return just_connected

    def _handle_sync(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            just_connected = self._touch_connection_locked(state)
            cmds = self._drain_commands_locked()
        if just_connected:
            self.game_connected.emit("逃离鸭科夫")
        return cmds

    def _handle_event(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        event_type = str(payload.get("eventType") or "").strip()
        detail = str(payload.get("detail") or "").strip()
        urgent = bool(payload.get("urgent", False)) or (event_type in URGENT_EVENTS)
        state = payload.get("state")
        if not isinstance(state, dict):
            state = {}

        now = time.monotonic()
        should_emit = False
        with self._lock:
            just_connected = self._touch_connection_locked(state)
            if event_type == "enter_raid":
                self._session_stats["raids"] += 1
            elif event_type == "evacuated":
                self._session_stats["evacuations"] += 1
            elif event_type == "player_dead":
                self._session_stats["deaths"] += 1
            elif event_type == "copilot_kill":
                self._session_stats["total_copilot_kills"] += 1

            if event_type and event_type != "action_result":
                min_cd = EVENT_COOLDOWN_SEC.get(event_type, 15.0)
                last_same = self._last_event_ts.get(event_type, 0.0)
                global_gap = 4.5 if urgent else 10.0
                if (now - last_same) >= min_cd and (now - self._last_global_event_ts) >= global_gap:
                    self._last_event_ts[event_type] = now
                    self._last_global_event_ts = now
                    should_emit = True
            cmds = self._drain_commands_locked()

        if just_connected:
            self.game_connected.emit("逃离鸭科夫")
        if should_emit:
            self.game_event_received.emit(event_type, detail, urgent, dict(state))
        return cmds

    def _check_timeout(self) -> None:
        disconnected = False
        duration_min = 0.0
        stats_copy: dict[str, int] = {}
        with self._lock:
            if self._connected and (time.monotonic() - self._last_heartbeat) >= 12.0:
                self._connected = False
                duration_min = max(0.1, (time.monotonic() - self._connected_at) / 60.0)
                stats_copy = dict(self._session_stats)
                self._outgoing.clear()
                disconnected = True
        if disconnected:
            self.game_disconnected.emit("逃离鸭科夫", duration_min, stats_copy)

    def build_live_game_context(self) -> str:
        """Build a compact real-time Duckov HUD summary for LLM prompts."""
        if not self.is_active():
            return ""
        s = self.get_latest_state()
        if not s:
            return GAME_COPILOT_ACTION_PROMPT

        in_game = bool(s.get("inGame", False))
        scene = str(s.get("sceneName") or "未知区域")
        if not in_game:
            return (
                GAME_COPILOT_ACTION_PROMPT
                + f"\n【当前局内状态】游戏已启动，目前还在主菜单/加载中（{scene}）。"
            )

        mode_label = "安全基地" if s.get("isBase") else ("搜打撤战局中" if s.get("isRaid") else "场景中")
        hp = s.get("hp", 0)
        max_hp = s.get("maxHp", 100)
        hp_pct = s.get("hpPct", 100)
        energy = s.get("energy", 100)
        water = s.get("water", 100)
        weight = s.get("weight", 0)
        max_weight = s.get("maxWeight", 100)
        weight_tag = "【超重!】" if s.get("isOverweight") else ("【偏重】" if s.get("isHeavy") else "正常")

        enemy_cnt = int(s.get("nearbyEnemyCount") or 0)
        if enemy_cnt > 0:
            enemy_txt = (
                f"附近有 {enemy_cnt} 名敌人，最近的是【{s.get('nearestEnemyName') or '敌人'}】"
                f"（{s.get('nearestEnemyDir') or '附近'} {s.get('nearestEnemyDist')}m，剩余血量 {s.get('nearestEnemyHpPct')}%）"
            )
        else:
            enemy_txt = "28米内未发现敌人"

        box_cnt = int(s.get("nearbyLootboxCount") or 0)
        if box_cnt > 0:
            box_txt = f"附近有 {box_cnt} 个未开箱（最近在{s.get('nearestLootboxDir')} {s.get('nearestLootboxDist')}m）"
        else:
            box_txt = "附近没有未开箱子"

        def _cd_str(val: Any) -> str:
            sec = float(val or 0.0)
            return "就绪" if sec <= 0.1 else f"冷却剩{int(round(sec))}秒"

        skills_txt = (
            f"奶血(heal):{_cd_str(s.get('healCdLeft'))} | "
            f"星芒弹(shoot):{_cd_str(s.get('shootCdLeft'))} | "
            f"嗅探(scout):{_cd_str(s.get('scoutCdLeft'))} | "
            f"投喂(feed):{_cd_str(s.get('feedCdLeft'))}"
        )

        lines = [
            GAME_COPILOT_ACTION_PROMPT,
            f"【当前局内实时状态】{mode_label}（{scene}）",
            f"- 玩家血量：{hp}/{max_hp}（{hp_pct}%）{'【已阵亡】' if s.get('isDead') else ''} | 能量：{energy} | 水分：{water}",
            f"- 负重：{weight}/{max_weight}kg（{weight_tag}） | 本局击杀：{s.get('raidKills', 0)}（猫猫星芒弹补刀：{s.get('copilotKills', 0)}）",
            f"- 敌情：{enemy_txt}",
            f"- 物资：{box_txt}",
            f"- 技能冷却：{skills_txt}",
        ]
        return "\n".join(lines)
