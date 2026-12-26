"""Shared memory bridge (soul_anchor, memories, shared_context, diary) + local SQLite session history."""

from __future__ import annotations

import contextlib
import copy
import ctypes
import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from core.config import atomic_write_json

SHARED_MUTEX_NAME = r"Local\AntigravityGlobalMemoryFileLock"
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080


def now_iso() -> str:
    """Return local ISO-8601 timestamp with timezone offset."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    """Return YYYY-MM-DD local date string."""
    return datetime.now().strftime("%Y-%m-%d")


def _extract_tokens(text: str) -> set[str]:
    """Extract lowercase ASCII words and Chinese bigrams/unigrams for lightweight scoring."""
    tokens: set[str] = set()
    lowered = text.lower()
    for word in re.findall(r"[a-z0-9_+-]{2,}", lowered):
        tokens.add(word)
    for chunk in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(chunk) == 1:
            tokens.add(chunk)
        else:
            for i in range(len(chunk) - 1):
                tokens.add(chunk[i : i + 2])
    return tokens


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    """Cross-process Windows named mutex shared with Antigravity global-memory-mcp."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, SHARED_MUTEX_NAME)
    if not handle:
        raise OSError("Failed to create shared global memory mutex")
    acquired = False
    try:
        wait_res = kernel32.WaitForSingleObject(handle, int(max(1.0, timeout_sec) * 1000))
        if wait_res not in (WAIT_OBJECT_0, WAIT_ABANDONED):
            raise TimeoutError(f"Timed out waiting for shared mutex: {SHARED_MUTEX_NAME}")
        acquired = True
        yield
    finally:
        if acquired:
            kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)


class MemoryStore:
    """Coordinates local/shared memory JSON files and local pet_sessions.db."""

    def __init__(
        self,
        shared_dir: Path,
        db_path: Path,
        diary_json_path: Path | None = None,
        diary_md_path: Path | None = None,
    ) -> None:
        self.shared_dir = Path(shared_dir)
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path)
        self.lock_path = self.shared_dir / ".global_memory.lock"
        self.soul_path = self.shared_dir / "soul_anchor.md"
        self.memories_path = self.shared_dir / "memories.json"
        self.shared_context_path = self.shared_dir / "shared_context.json"
        self.diary_json_path = Path(diary_json_path) if diary_json_path else (self.shared_dir / "diary.json")
        self.diary_md_path = Path(diary_md_path) if diary_md_path else (self.shared_dir / "diary.md")
        self.persona: dict[str, str] = {}
        self._json_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._json_cache_lock = threading.Lock()
        self._init_db()

    def set_diary_paths(self, diary_json_path: Path, diary_md_path: Path) -> None:
        """Update active diary JSON and Markdown file paths at runtime."""
        self.diary_json_path = Path(diary_json_path)
        self.diary_md_path = Path(diary_md_path)

    def set_persona(self, persona: dict[str, Any] | None) -> None:
        """Update active persona settings (pet_name, user_callname, custom_soul_prompt) at runtime."""
        p = persona if isinstance(persona, dict) else {}
        self.persona = {
            "pet_name": str(p.get("pet_name") or "猫猫").strip() or "猫猫",
            "user_callname": str(p.get("user_callname") or "").strip(),
            "custom_soul_prompt": str(p.get("custom_soul_prompt") or "").strip(),
        }

    def ensure_diary_markdown(self) -> Path:
        """Ensure diary.md exists (creating a clean stub if empty) and return its path."""
        self.diary_md_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.diary_md_path.exists():
            self.diary_md_path.write_text(
                "# 相处日记\n\n> 还没有日记记录。和桌宠说「晚安」，或点托盘菜单里的「整理今日相处日记」，就会自动记录今天的回忆。\n",
                encoding="utf-8",
            )
        return self.diary_md_path

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    emotion TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            # 首次升级兼容：若尚未记录水位线，则以当前最新消息 id 为起点，避免重炒历史冷饭
            existing_wm = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_checkpoint_msg_id'"
            ).fetchone()
            if existing_wm is None:
                max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('last_checkpoint_msg_id', ?)",
                    (str(int(max_id)),),
                )
            conn.commit()

    def get_last_checkpoint_msg_id(self) -> int:
        """Return the last message ID already summarized into shared_context."""
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_checkpoint_msg_id'"
            ).fetchone()
        if not row:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def set_last_checkpoint_msg_id(self, msg_id: int) -> None:
        """Monotonically advance the shared_context summary watermark."""
        target = int(msg_id)
        if target <= 0:
            return
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_checkpoint_msg_id'"
            ).fetchone()
            current = int(row[0]) if row and str(row[0]).isdigit() else 0
            if target > current:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_checkpoint_msg_id', ?)",
                    (str(target),),
                )
                conn.commit()

    def append_chat_message(self, role: str, content: str, emotion: str = "") -> None:
        """Persist a raw desktop chat message to local SQLite."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO messages (role, emotion, content, created_at) VALUES (?, ?, ?, ?)",
                (role, emotion, content, now_iso()),
            )
            conn.commit()

    def get_recent_messages(
        self,
        limit: int = 12,
        since_iso: str = "",
        after_id: int = 0,
    ) -> list[dict[str, Any]]:
        """Return recent local chat messages in chronological order, optionally filtered by created_at >= since_iso and id > after_id."""
        clauses: list[str] = []
        params: list[Any] = []
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        if after_id > 0:
            clauses.append("id > ?")
            params.append(int(after_id))
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                f"SELECT id, role, emotion, content, created_at FROM messages {where_sql}ORDER BY id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        rows.reverse()
        return [
            {"id": int(r[0]), "role": r[1], "emotion": r[2], "content": r[3], "created_at": r[4]}
            for r in rows
        ]

    def clear_chat_history(self) -> None:
        """Clear local raw conversation history without touching shared global memory."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM messages")
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_checkpoint_msg_id', '0')"
            )
            conn.commit()

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return copy.deepcopy(default)
        try:
            st = path.stat()
            cache_key = str(path.resolve())
            with self._json_cache_lock:
                cached = self._json_cache.get(cache_key)
                if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    return copy.deepcopy(cached[2])
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                with self._json_cache_lock:
                    self._json_cache[cache_key] = (st.st_mtime_ns, st.st_size, data)
                return copy.deepcopy(data)
        except Exception:
            pass
        return copy.deepcopy(default)

    def read_soul_anchor(self) -> str:
        """Load shared soul_anchor.md text."""
        if not self.soul_path.exists():
            return (
                "你是猫猫，用户的平等桌面伙伴。口语自然简短（1～3句），"
                "每条回复开头附带 [开心] [吐槽] [思考] [委屈] [困] [惊讶] 之一。"
            )
        return self.soul_path.read_text(encoding="utf-8").strip()

    def load_memories(self) -> list[dict[str, Any]]:
        """Load memories from memories.json safely."""
        data = self._read_json(self.memories_path, {"version": 1, "memories": []})
        items = data.get("memories", [])
        return items if isinstance(items, list) else []

    def search_memories(self, query: str, limit: int = 3, exclude_pinned: bool = True) -> list[dict[str, Any]]:
        """Score memories using Chinese bigram + keyword overlap."""
        q_tokens = _extract_tokens(query)
        if not q_tokens:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for item in self.load_memories():
            if exclude_pinned and item.get("pinned"):
                continue
            text = " ".join(
                [str(item.get("content", ""))]
                + [str(t) for t in (item.get("tags") or [])]
                + [str(item.get("category", ""))]
            )
            t_tokens = _extract_tokens(text)
            overlap = len(q_tokens & t_tokens)
            if overlap <= 0:
                continue
            score = overlap / max(1.0, len(q_tokens) ** 0.5)
            scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:limit]]

    def load_shared_context(self, max_age_hours: int = 72, limit: int = 6) -> list[dict[str, Any]]:
        """Load recent hot context entries from shared_context.json."""
        data = self._read_json(self.shared_context_path, {"version": 1, "entries": []})
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            return []
        cutoff = datetime.now().astimezone() - timedelta(hours=max_age_hours)
        recent: list[dict[str, Any]] = []
        for item in entries:
            ts = str(item.get("createdAt", ""))
            try:
                dt = datetime.fromisoformat(ts)
                if dt.tzinfo is None:
                    dt = dt.astimezone()
                if dt < cutoff:
                    continue
            except ValueError:
                pass
            recent.append(item)
        return recent[-limit:]

    def append_shared_context(
        self,
        summary: str,
        topics: list[str] | None = None,
        mood: str = "平静",
        source: str = "catgirl-pet",
    ) -> dict[str, Any]:
        """Append a hot context checkpoint to shared_context.json under cross-process file lock."""
        clean_summary = summary.strip()
        if not clean_summary:
            raise ValueError("shared_context summary must not be empty")
        entry = {
            "id": f"ctx_{uuid.uuid4().hex[:8]}",
            "source": source,
            "summary": clean_summary,
            "topics": [t.strip() for t in (topics or []) if t.strip()][:6],
            "mood": mood.strip() or "平静",
            "createdAt": now_iso(),
        }
        with file_lock(self.lock_path):
            data = self._read_json(self.shared_context_path, {"version": 1, "entries": []})
            entries = data.get("entries", [])
            if not isinstance(entries, list):
                entries = []
            # Keep last 7 days and at most 60 entries
            cutoff = datetime.now().astimezone() - timedelta(days=7)
            pruned: list[dict[str, Any]] = []
            for item in entries:
                ts = str(item.get("createdAt", ""))
                try:
                    dt = datetime.fromisoformat(ts)
                    if dt.tzinfo is None:
                        dt = dt.astimezone()
                    if dt < cutoff:
                        continue
                except ValueError:
                    pass
                pruned.append(item)
            pruned.append(entry)
            data["version"] = 1
            data["entries"] = pruned[-60:]
            atomic_write_json(self.shared_context_path, data)
        return entry

    def load_diary_entries(self, limit: int = 2) -> list[dict[str, Any]]:
        """Load most recent diary entries."""
        data = self._read_json(self.diary_json_path, {"version": 1, "entries": []})
        entries = data.get("entries", [])
        if not isinstance(entries, list):
            return []
        return entries[-limit:]

    def get_today_diary_entry(self) -> dict[str, Any] | None:
        """Return today's diary entry if present."""
        today = today_str()
        data = self._read_json(self.diary_json_path, {"version": 1, "entries": []})
        for entry in data.get("entries", []):
            if str(entry.get("date", "")).startswith(today):
                return entry
        return None

    def merge_today_diary(
        self,
        title: str,
        content: str,
        mood: str = "温暖",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create or merge today's entry in diary.json and regenerate diary.md safely."""
        today = today_str()
        clean_title = title.strip() or f"{today} 的桌面陪伴"
        clean_content = content.strip()
        if not clean_content:
            raise ValueError("Diary content must not be empty")
        clean_tags = [t.strip() for t in (tags or []) if t.strip()]

        with file_lock(self.lock_path):
            data = self._read_json(self.diary_json_path, {"version": 1, "entries": []})
            entries = data.get("entries", [])
            if not isinstance(entries, list):
                entries = []

            existing_idx = None
            for idx, item in enumerate(entries):
                if str(item.get("date", "")).startswith(today):
                    existing_idx = idx
                    break

            ts = now_iso()
            if existing_idx is not None:
                entry = dict(entries[existing_idx])
                prev_content = str(entry.get("content", "")).strip()
                if prev_content and clean_content not in prev_content:
                    entry["content"] = f"{prev_content}\n\n{clean_content}"
                elif not prev_content:
                    entry["content"] = clean_content
                if title.strip():
                    entry["title"] = clean_title
                if mood.strip():
                    entry["mood"] = mood.strip()
                merged_tags = list(dict.fromkeys([*(entry.get("tags") or []), *clean_tags]))
                entry["tags"] = merged_tags
                entry["updatedAt"] = ts
                entries[existing_idx] = entry
            else:
                entry = {
                    "id": f"diary_{uuid.uuid4().hex[:8]}",
                    "date": today,
                    "title": clean_title,
                    "content": clean_content,
                    "mood": mood.strip() or "温暖",
                    "tags": clean_tags,
                    "pinned": False,
                    "createdAt": ts,
                    "updatedAt": ts,
                }
                entries.append(entry)

            data["version"] = 1
            data["entries"] = entries
            atomic_write_json(self.diary_json_path, data)
            self._write_diary_markdown(entries)
        return entry

    def _write_diary_markdown(self, entries: list[dict[str, Any]]) -> None:
        """Render readable diary.md alongside diary.json using the exact same layout as global-memory-mcp."""
        lines = ["# 猫猫的相处日记", ""]
        sorted_entries = sorted(
            entries,
            key=lambda x: (str(x.get("date", "")), str(x.get("updatedAt", ""))),
            reverse=True,
        )
        for item in sorted_entries:
            date_s = item.get("date", "")
            title_s = str(item.get("title", "")).strip() or "日常点滴"
            pin_s = " 📌" if item.get("pinned") else ""
            mood_s = str(item.get("mood", "")).strip()
            tags_s = " / ".join(item.get("tags") or [])
            lines.append(f"## {date_s} · {title_s}{pin_s}")
            meta = []
            if mood_s:
                meta.append(f"心情：{mood_s}")
            if tags_s:
                meta.append(f"标签：{tags_s}")
            if item.get("id"):
                meta.append(f"ID：`{item['id']}`")
            if meta:
                lines.append(f"> {' | '.join(meta)}")
            lines.append("")
            lines.append(str(item.get("content", "")).strip())
            lines.append("")
            lines.append("---")
            lines.append("")
        tmp_path = self.diary_md_path.with_suffix(".md.tmp")
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self.diary_md_path)

    def build_messages(
        self,
        user_text: str,
        history_limit: int = 12,
        extra_instruction: str = "",
        history_since_iso: str = "",
    ) -> list[dict[str, str]]:
        """Assemble lean prompt context: soul_anchor/persona + pinned + hot context + recent diary + associations + history."""
        custom_soul = str(self.persona.get("custom_soul_prompt") or "").strip()
        soul = custom_soul if custom_soul else self.read_soul_anchor()
        memories = self.load_memories()
        pinned = [m for m in memories if m.get("pinned")]
        associated = self.search_memories(user_text, limit=3, exclude_pinned=True)
        hot_ctx = self.load_shared_context(max_age_hours=48, limit=5)
        recent_diary = self.load_diary_entries(limit=2)

        blocks: list[str] = [soul]

        pet_name = str(self.persona.get("pet_name") or "").strip()
        user_callname = str(self.persona.get("user_callname") or "").strip()
        identity_rules: list[str] = []
        if pet_name and pet_name != "猫猫":
            identity_rules.append(f"- 你现在的名字是「{pet_name}」，请以「{pet_name}」的身份自然互动。")
        if user_callname:
            identity_rules.append(f"- 请自然地称呼用户为「{user_callname}」。")
        if identity_rules:
            blocks.append("## 角色身份与称呼设定\n" + "\n".join(identity_rules))

        if pinned:
            pin_lines = [f"- {str(m.get('content', '')).strip()}" for m in pinned[:10]]
            blocks.append("## 置顶长期记忆\n" + "\n".join(pin_lines))

        if hot_ctx:
            ctx_lines = [
                f"- [{c.get('createdAt', '')[:16]} | {c.get('source', '')}] {c.get('summary', '')}"
                for c in hot_ctx
            ]
            blocks.append("## 近期跨端热记忆\n" + "\n".join(ctx_lines))

        if recent_diary:
            diary_lines = []
            for d in recent_diary:
                snippet = str(d.get("content", "")).replace("\n", " ").strip()
                if len(snippet) > 180:
                    snippet = snippet[:180] + "…"
                diary_lines.append(f"- [{d.get('date', '')} {d.get('title', '')}] {snippet}")
            blocks.append("## 近两天相处日记摘要\n" + "\n".join(diary_lines))

        if associated:
            assoc_lines = [f"- {str(m.get('content', '')).strip()}" for m in associated]
            blocks.append("## 相关历史联想\n" + "\n".join(assoc_lines))

        blocks.append(f"## 当前时间\n{datetime.now().strftime('%Y-%m-%d %H:%M (%A)')}")
        if extra_instruction:
            blocks.append(f"## 本轮特别提示\n{extra_instruction}")

        messages: list[dict[str, str]] = [{"role": "system", "content": "\n\n".join(blocks)}]
        for msg in self.get_recent_messages(limit=history_limit, since_iso=history_since_iso):
            role = "assistant" if msg["role"] == "assistant" else "user"
            messages.append({"role": role, "content": msg["content"]})
        messages.append({"role": "user", "content": user_text})
        return messages
