"""OpenAI-compatible and Google Vertex AI / Gemini native REST LLM client with emotion tag parsing."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

VERTEX_COMMON_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite",
    "gemini-4-neon",
    "gemini-helium",
)

_GOOGLE_TOKEN_LOCK = threading.Lock()
# cache_key -> (access_token, expires_at_mono, project_id, cred_type)
_GOOGLE_TOKEN_CACHE: dict[str, tuple[str, float, str, str]] = {}


def _default_adc_path() -> Path | None:
    env_p = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if env_p:
        p = Path(env_p)
        if p.is_file():
            return p
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        p = Path(appdata) / "gcloud" / "application_default_credentials.json"
        if p.is_file():
            return p
    home_p = Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
    if home_p.is_file():
        return home_p
    return None


def _load_google_cred_dict(api_key: str) -> tuple[dict[str, Any] | None, str]:
    """Detect whether api_key is 'ADC', a local Google credential JSON file path, or raw JSON text."""
    raw = (api_key or "").strip()
    if not raw:
        return None, ""
    if raw.upper() == "ADC":
        p = _default_adc_path()
        if p is None:
            raise RuntimeError(
                "未找到本地 ADC 凭据文件（%APPDATA%\\gcloud\\application_default_credentials.json），"
                "请先运行 gcloud auth application-default login 或改选服务账号 JSON 文件。"
            )
        data = json.loads(p.read_text(encoding="utf-8"))
        return data, f"file:{p.resolve()}"

    if raw.startswith("{") and raw.endswith("}"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("type") in ("service_account", "authorized_user"):
                return data, f"inline:{hash(raw)}"
        except Exception:
            return None, ""

    unquoted = raw.strip('"').strip("'")
    if unquoted.lower().endswith(".json") or os.path.sep in unquoted or "/" in unquoted:
        p = Path(unquoted)
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("type") in ("service_account", "authorized_user"):
                return data, f"file:{p.resolve()}"
            raise RuntimeError(f"JSON 文件 {p.name} 不是有效的 Google 服务账号或 ADC 凭据（缺少 type 字段）。")
        if unquoted.lower().endswith(".json"):
            raise RuntimeError(f"找不到 Google 凭据文件：{unquoted}")
    return None, ""


def _resolve_google_oauth_token(cred: dict[str, Any], cache_key: str) -> tuple[str, str, str]:
    """Exchange a Google service_account or authorized_user (ADC) credential for a cached OAuth2 access token.

    Returns (access_token, project_id, cred_type).
    """
    now = time.monotonic()
    with _GOOGLE_TOKEN_LOCK:
        cached = _GOOGLE_TOKEN_CACHE.get(cache_key)
        if cached and now < cached[1] - 300.0:
            return cached[0], cached[2], cached[3]

    cred_type = str(cred.get("type") or "").strip()
    if cred_type == "service_account":
        try:
            from google.auth import crypt as ga_crypt
            from google.auth import jwt as ga_jwt
        except Exception as exc:
            raise RuntimeError(
                f"使用 Vertex AI 服务账号 JSON 需要 google-auth 库（pip install google-auth）：{exc}"
            ) from exc

        token_uri = str(cred.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
        client_email = str(cred.get("client_email") or "").strip()
        project_id = str(cred.get("project_id") or "").strip()
        if not client_email or not cred.get("private_key"):
            raise RuntimeError("服务账号 JSON 缺少 client_email 或 private_key 字段。")

        signer = ga_crypt.RSASigner.from_service_account_info(cred)
        iat = int(time.time())
        jwt_payload = {
            "iss": client_email,
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "aud": token_uri,
            "iat": iat,
            "exp": iat + 3600,
        }
        assertion = ga_jwt.encode(signer, jwt_payload).decode("ascii")
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google 服务账号换取令牌失败（HTTP {resp.status_code}）：{resp.text[:180]}")
        tok_data = resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        expires_in = float(tok_data.get("expires_in") or 3600)
        if not access_token:
            raise RuntimeError("Google OAuth2 未返回 access_token。")
        with _GOOGLE_TOKEN_LOCK:
            _GOOGLE_TOKEN_CACHE[cache_key] = (access_token, time.monotonic() + expires_in, project_id, cred_type)
        return access_token, project_id, cred_type

    if cred_type == "authorized_user":
        token_uri = str(cred.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
        project_id = str(cred.get("quota_project_id") or "").strip()
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                token_uri,
                data={
                    "grant_type": "refresh_token",
                    "client_id": str(cred.get("client_id") or ""),
                    "client_secret": str(cred.get("client_secret") or ""),
                    "refresh_token": str(cred.get("refresh_token") or ""),
                },
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google ADC 刷新令牌失败（HTTP {resp.status_code}）：{resp.text[:180]}")
        tok_data = resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        expires_in = float(tok_data.get("expires_in") or 3600)
        if not access_token:
            raise RuntimeError("Google ADC 未返回 access_token。")
        with _GOOGLE_TOKEN_LOCK:
            _GOOGLE_TOKEN_CACHE[cache_key] = (access_token, time.monotonic() + expires_in, project_id, cred_type)
        return access_token, project_id, cred_type

    raise RuntimeError(f"不支持的 Google 凭据类型：{cred_type}")


def is_gemini_native_url(base_url: str) -> bool:
    """Return True if base_url targets Google Vertex AI or Gemini native generateContent REST API."""
    raw = (base_url or "").strip().lower()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if "aiplatform.googleapis.com" in host:
        return "/endpoints/openapi" not in path
    if "generativelanguage.googleapis.com" in host:
        return "/openai" not in path
    return False


def build_gemini_endpoint(base_url: str, model: str, project_id: str = "") -> str:
    """Build a valid Vertex AI or Gemini generateContent endpoint URL from flexible user input."""
    raw = (base_url or "").strip().rstrip("/")
    clean_model = (model or "").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[len("models/") :]
    if project_id:
        for placeholder in ("你的PROJECT_ID", "YOUR_PROJECT_ID", "{PROJECT_ID}", "<PROJECT_ID>"):
            if placeholder in raw:
                raw = raw.replace(placeholder, project_id)
    if ":generateContent" in raw or ":streamGenerateContent" in raw:
        return raw
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")

    if "aiplatform.googleapis.com" in host:
        if project_id and "/projects/" not in path:
            scheme = parsed.scheme or "https"
            netloc = parsed.netloc or host
            loc = "global"
            if host != "aiplatform.googleapis.com" and host.endswith("-aiplatform.googleapis.com"):
                loc = host[: -len("-aiplatform.googleapis.com")] or "global"
            return (
                f"{scheme}://{netloc}/v1/projects/{project_id}/locations/{loc}"
                f"/publishers/google/models/{clean_model}:generateContent"
            )
        if path.endswith("/publishers/google/models") or path.endswith("/models"):
            return f"{raw}/{clean_model}:generateContent"
        if "/publishers/google/models/" in path:
            return f"{raw}:generateContent"
        if "/projects/" in path and "/locations/" in path:
            return f"{raw}/publishers/google/models/{clean_model}:generateContent"
        if path in ("", "/v1", "/v1beta1"):
            prefix = raw if path else f"{raw}/v1"
            return f"{prefix}/publishers/google/models/{clean_model}:generateContent"
        return f"{raw}/{clean_model}:generateContent"

    # generativelanguage.googleapis.com native REST
    if path.endswith("/models"):
        return f"{raw}/{clean_model}:generateContent"
    if "/models/" in path:
        return f"{raw}:generateContent"
    prefix = raw if path else f"{raw}/v1beta"
    return f"{prefix}/models/{clean_model}:generateContent"


def resolve_gemini_request(base_url: str, model: str, api_key: str) -> tuple[str, dict[str, str]]:
    """Resolve endpoint URL and auth headers for Vertex AI / Gemini (API key, OAuth2 token, Service Account JSON, or ADC)."""
    cred, cache_key = _load_google_cred_dict(api_key)
    if cred is not None:
        access_token, project_id, cred_type = _resolve_google_oauth_token(cred, cache_key)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        }
        if cred_type == "authorized_user" and project_id:
            headers["x-goog-user-project"] = project_id
        return build_gemini_endpoint(base_url, model, project_id=project_id), headers
    return build_gemini_endpoint(base_url, model), build_gemini_headers(api_key)


def build_gemini_headers(api_key: str) -> dict[str, str]:
    """Use x-goog-api-key for Google API keys (AQ./AIza.) and Bearer for OAuth2 tokens / Service Account / ADC."""
    headers = {"Content-Type": "application/json"}
    key = (api_key or "").strip()
    if not key:
        return headers
    cred, cache_key = _load_google_cred_dict(key)
    if cred is not None:
        access_token, project_id, cred_type = _resolve_google_oauth_token(cred, cache_key)
        headers["Authorization"] = f"Bearer {access_token}"
        if cred_type == "authorized_user" and project_id:
            headers["x-goog-user-project"] = project_id
        return headers
    if key.startswith("ya29."):
        headers["Authorization"] = f"Bearer {key}"
    else:
        headers["x-goog-api-key"] = key
    return headers


def _openai_content_to_gemini_parts(content: Any) -> list[dict[str, Any]]:
    """Convert OpenAI message content (str or multimodal list) into Gemini parts."""
    parts: list[dict[str, Any]] = []
    if isinstance(content, str):
        if content.strip():
            parts.append({"text": content})
        return parts
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str) and block.strip():
                parts.append({"text": block})
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype == "text" or ("text" in block and btype != "image_url"):
                txt = str(block.get("text") or "")
                if txt.strip():
                    parts.append({"text": txt})
            elif btype == "image_url":
                img_obj = block.get("image_url")
                img_url = img_obj.get("url", "") if isinstance(img_obj, dict) else str(img_obj or "")
                m = re.match(r"^data:([^;]+);base64,(.+)$", img_url, re.DOTALL)
                if m:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": m.group(1).strip(),
                                "data": m.group(2).strip(),
                            }
                        }
                    )
    return parts


def convert_openai_messages_to_gemini_payload(
    messages: list[dict[str, Any]],
    temperature: float | None = None,
    max_tokens: int | None = None,
    json_mode: bool = False,
    model: str = "",
) -> dict[str, Any]:
    """Translate OpenAI chat messages & options into Vertex AI / Gemini generateContent JSON payload."""
    system_texts: list[str] = []
    contents: list[dict[str, Any]] = []

    for msg in messages:
        role_raw = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if role_raw in ("system", "developer"):
            parts = _openai_content_to_gemini_parts(content)
            for p in parts:
                if "text" in p and p["text"].strip():
                    system_texts.append(p["text"].strip())
            continue

        gem_role = "model" if role_raw == "assistant" else "user"
        parts = _openai_content_to_gemini_parts(content)
        if not parts:
            continue
        if contents and contents[-1]["role"] == gem_role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": gem_role, "parts": parts})

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "你好"}]}]

    gen_cfg: dict[str, Any] = {}
    if temperature is not None:
        gen_cfg["temperature"] = float(temperature)
    if max_tokens is not None:
        # Leave headroom for Gemini 2.5 / 3.x / 4.x thinking tokens and tune thinkingLevel for fast, complete replies
        eff_max = int(max_tokens)
        m_low = (model or "").lower()
        is_modern_gemini = (
            "gemini-3" in m_low
            or "gemini-4" in m_low
            or "gemini-helium" in m_low
            or "gemini-omni" in m_low
        )
        if is_modern_gemini:
            if ("flash" in m_low or "lite" in m_low) and "3.8" not in m_low:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
                if eff_max < 1024:
                    eff_max = 1024
            else:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
                if eff_max < 2048:
                    eff_max = 2048
        elif "2.5" in m_low and eff_max < 1024:
            eff_max = 1024
        gen_cfg["maxOutputTokens"] = eff_max
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    payload: dict[str, Any] = {"contents": contents}
    if system_texts:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_texts)}]}
    if gen_cfg:
        payload["generationConfig"] = gen_cfg
    return payload


def _extract_gemini_response(data: dict[str, Any]) -> tuple[str, str, dict[str, int]]:
    """Extract (content_text, thought_text, normalized_usage) from Gemini generateContent response."""
    usage_meta = data.get("usageMetadata") if isinstance(data, dict) else None
    usage: dict[str, int] = {}
    if isinstance(usage_meta, dict):
        p_tok = int(usage_meta.get("promptTokenCount") or 0)
        c_tok = int(usage_meta.get("candidatesTokenCount") or 0)
        t_tok = int(usage_meta.get("totalTokenCount") or (p_tok + c_tok))
        usage = {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
        }

    candidates = data.get("candidates") if isinstance(data, dict) else None
    if not isinstance(candidates, list) or not candidates:
        return "", "", usage

    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content_obj = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content_obj.get("parts") if isinstance(content_obj.get("parts"), list) else []

    answer_parts: list[str] = []
    thought_parts: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        txt = p.get("text")
        if not isinstance(txt, str) or not txt.strip():
            continue
        if p.get("thought") is True:
            thought_parts.append(txt.strip())
        else:
            answer_parts.append(txt.strip())

    return "\n".join(answer_parts).strip(), "\n".join(thought_parts).strip(), usage

VALID_EMOTIONS = ("开心", "吐槽", "思考", "委屈", "困", "惊讶")
VALID_ACTIONS = (
    "sit",
    "sleep",
    "stand",
    "edge_sit",
    "edge_peek",
    "walk_left",
    "walk_right",
    "walk_center",
    "walk_cursor",
    "walk_dodge",
    "walk_corner",
)
ACTION_TAG_RE = re.compile(
    r"[`*_\s]*[\[【]\s*ACTION\s*[:：]\s*(sit|sleep|stand|edge_sit|edge_peek|walk_left|walk_right|walk_center|walk_cursor|walk_dodge|walk_corner)\s*[\]】][`*_\s]*",
    re.IGNORECASE,
)
VALID_GAME_ACTIONS = (
    "heal",
    "shoot",
    "scout",
    "feed",
    "cheer",
    "toggle_auto",
    "toggle_orb",
)
GAME_ACTION_TAG_RE = re.compile(
    r"[`*_\s]*[\[【]\s*(?:GAME_)?ACTION\s*[:：]\s*(heal|shoot|scout|feed|cheer|toggle_auto|toggle_orb)\s*[\]】][`*_\s]*",
    re.IGNORECASE,
)
_EMOTION_ALIAS_MAP = {
    "开心": "开心",
    "高兴": "开心",
    "大笑": "开心",
    "笑死": "开心",
    "兴奋": "开心",
    "激动": "开心",
    "吐槽": "吐槽",
    "无语": "吐槽",
    "无奈": "吐槽",
    "调侃": "吐槽",
    "坏笑": "吐槽",
    "思考": "思考",
    "严肃": "思考",
    "感慨": "思考",
    "沉思": "思考",
    "委屈": "委屈",
    "心酸": "委屈",
    "感动": "委屈",
    "难过": "委屈",
    "泪目": "委屈",
    "破防": "委屈",
    "哭": "委屈",
    "困": "困",
    "疲惫": "困",
    "打哈欠": "困",
    "惊讶": "惊讶",
    "震惊": "惊讶",
    "吓一跳": "惊讶",
    "震撼": "惊讶",
}
_WRAP = r"[`*_\s]*"
EMOTION_PREFIX_RE = re.compile(
    rf"^{_WRAP}[\[【]\s*([^\[\]【】\s]{{1,6}})\s*[\]】]{_WRAP}[:：\-—]*\s*"
)
SKIP_REPLY_RE = re.compile(
    rf"^{_WRAP}(?:[\[【]\s*跳过\s*[\]】]|跳过[。！!～~]*){_WRAP}$"
)


def is_skip_reply(raw_text: str) -> bool:
    """Return True if the model decided to stay silent on this watch tick."""
    return bool(SKIP_REPLY_RE.match((raw_text or "").strip()))


def _strip_inline_think_blocks(text: str) -> str:
    """Remove inline <think>...</think> (or unclosed trailing <think>...) blocks from model content."""
    if not text or "<think" not in text.lower():
        return text
    cleaned = re.sub(r"<think\b[^>]*>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<think\b[^>]*>.*$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned.strip()


def _extract_message_content(msg: dict[str, Any]) -> tuple[str, str]:
    """Extract (content_text, reasoning_text) from OpenAI-compatible message dicts."""
    raw_content = msg.get("content")
    content_text = ""
    if isinstance(raw_content, str):
        content_text = raw_content.strip()
    elif isinstance(raw_content, list):
        parts: list[str] = []
        for block in raw_content:
            if isinstance(block, dict):
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif isinstance(block, str) and block.strip():
                parts.append(block.strip())
        content_text = " ".join(parts).strip()

    content_text = _strip_inline_think_blocks(content_text)
    raw_reasoning = msg.get("reasoning_content")
    reasoning_text = raw_reasoning.strip() if isinstance(raw_reasoning, str) else ""
    return content_text, reasoning_text


def _summarize_reasoning_fallback(reasoning_text: str, max_chars: int = 120) -> str:
    """Take the tail sentences of reasoning_content as a concise fallback when content is empty."""
    cleaned = re.sub(r"\s+", " ", (reasoning_text or "")).strip()
    if not cleaned:
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?\.])\s*", cleaned) if s.strip()]
    if sentences:
        picked: list[str] = []
        total = 0
        for s in reversed(sentences):
            if picked and total + len(s) > max_chars:
                break
            picked.append(s)
            total += len(s)
            if len(picked) >= 2:
                break
        tail = "".join(reversed(picked)).strip()
        if tail:
            return tail[:max_chars]
    return cleaned[-max_chars:]


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Parse JSON object from model output, tolerating code fences, unescaped newlines, or truncation."""
    text = (raw or "").strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()

    for candidate in (text,):
        try:
            obj = json.loads(candidate, strict=False)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0), strict=False)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # Regex fallback for minor quote/truncation errors in key string fields
    extracted: dict[str, Any] = {}
    for key in ("title", "content", "summary", "mood"):
        km = re.search(
            rf'"{key}"\s*:\s*"(.*?)"(?=\s*,\s*"[a-zA-Z_]+"\s*:|\s*\}}|$)',
            text,
            re.DOTALL,
        )
        if not km:
            # Handle truncated JSON where the closing quote of summary/content was cut off
            km = re.search(rf'"{key}"\s*:\s*"([^"]+)$', text, re.DOTALL)
        if km:
            val = km.group(1).replace('\\"', '"').replace("\\n", "\n").strip()
            if val:
                extracted[key] = val
    tm = re.search(r'"(?:tags|topics)"\s*:\s*\[(.*?)\]', text, re.DOTALL)
    if tm:
        extracted_list = re.findall(r'"([^"]+)"', tm.group(1))
        if extracted_list:
            key_list = "tags" if '"tags"' in text else "topics"
            extracted[key_list] = extracted_list
    return extracted if extracted else None


def extract_game_action_tag(raw_text: str) -> tuple[str | None, str]:
    """Extract optional [GAME_ACTION:xxx] tag anywhere in the reply and strip all occurrences cleanly."""
    text = (raw_text or "").strip()
    if not text:
        return None, ""
    found: str | None = None
    for m in GAME_ACTION_TAG_RE.finditer(text):
        act = m.group(1).lower()
        if act in VALID_GAME_ACTIONS:
            found = act
            break
    cleaned = GAME_ACTION_TAG_RE.sub(" ", text).strip()
    cleaned = re.sub(r"[\[【]\s*(?:GAME_)?ACTION\s*[:：]?[^\]]*$", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return found, cleaned


def extract_action_tag(raw_text: str) -> tuple[str | None, str]:
    """Extract optional [ACTION:xxx] tag anywhere in the reply and strip all occurrences cleanly."""
    text = (raw_text or "").strip()
    if not text:
        return None, ""
    found: str | None = None
    for m in ACTION_TAG_RE.finditer(text):
        act = m.group(1).lower()
        if act in VALID_ACTIONS:
            found = act
            break
    cleaned = ACTION_TAG_RE.sub(" ", text).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return found, cleaned


def parse_action_and_emotion(raw_text: str) -> tuple[str | None, str, str]:
    """Extract optional [ACTION:xxx] or [GAME_ACTION:xxx] and leading [emotion] tag."""
    game_action, stripped = extract_game_action_tag(raw_text)
    desk_action, stripped = extract_action_tag(stripped)
    emotion, clean_text = parse_emotion_reply(stripped)
    return (game_action or desk_action), emotion, clean_text


def parse_emotion_reply(raw_text: str) -> tuple[str, str]:
    """Extract leading [emotion] tag (even if wrapped in backticks/bold) and return (emotion, clean_text)."""
    _, text = extract_game_action_tag(raw_text)
    _, text = extract_action_tag(text)
    if is_skip_reply(text):
        return "跳过", ""

    detected_emotion: str | None = None
    # Strip one or more leading bracketed tags like `[思考]`, **[吐槽]**, 【委屈】
    for _ in range(3):
        match = EMOTION_PREFIX_RE.match(text)
        if not match:
            break
        raw_tag = match.group(1).strip()
        if raw_tag == "跳过":
            return "跳过", ""
        mapped = _EMOTION_ALIAS_MAP.get(raw_tag)
        if mapped is not None or len(raw_tag) <= 4:
            if detected_emotion is None and mapped is not None:
                detected_emotion = mapped
            text = text[match.end() :].strip()
        else:
            break

    return (detected_emotion or "开心"), (text or "嗯？")


def strip_emotion_prefix(text: str) -> str:
    """Remove any leading bracketed emotion/skip tags (including backtick/bold wrapped ones)."""
    _, clean = parse_emotion_reply(text)
    if clean == "嗯？" and not (text or "").strip():
        return ""
    # Re-check in case parse_emotion_reply returned placeholder for tag-only strings
    raw = (text or "").strip()
    cur = raw
    for _ in range(3):
        m = EMOTION_PREFIX_RE.match(cur)
        if not m:
            break
        cur = cur[m.end() :].strip()
    return cur


def _smart_truncate(text: str, max_len: int = 36) -> str:
    """Truncate cleanly at a sentence or punctuation boundary without breaking quotes or mid-word."""
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if len(clean) <= max_len:
        return clean

    head = clean[: max_len + 1]
    closers = "”’」』）)"
    # Prefer outer sentence boundary (。！？!?) then clause boundary (；;，,、— )
    for punct_group, min_ratio in (("。！？!?", 0.45), ("；;，,、— ", 0.50)):
        best = -1
        for i in range(len(head) - 1, -1, -1):
            ch = head[i]
            if ch not in punct_group:
                continue
            # Ignore punctuation that sits inside an unclosed quotation (e.g. “我徒弟！！”)
            prefix = head[:i]
            if prefix.count("“") > prefix.count("”") or prefix.count("「") > prefix.count("」"):
                continue
            end_pos = i + 1
            # Include immediately following closing quote/bracket if it fits
            while end_pos < len(head) and head[end_pos] in closers:
                end_pos += 1
            if end_pos <= max_len + 1 and end_pos >= int(max_len * min_ratio):
                best = end_pos
                break
        if best > 0:
            snippet = head[:best].rstrip("，,、；;— ")
            if best < len(clean) and snippet and snippet[-1] not in "。！？!?…～~":
                snippet += "…"
            return snippet

    return clean[: max(6, max_len - 1)].rstrip("，,、；;— “「(") + "…"


def _sanitize_summary_subject(summary: str) -> str:
    """Normalize accidental '主人' companion phrasing back to '用户'."""
    out = re.sub(r"\s+", " ", (summary or "")).strip()
    out = re.sub(r"陪主人(?=[看聊玩刷听等])", "陪用户", out)
    out = re.sub(r"和主人(?=[一起看聊玩])", "和用户", out)
    out = re.sub(r"与主人(?=[一起看聊玩])", "与用户", out)
    return out


class LLMClient:
    """Thin OpenAI-compatible chat completions wrapper for deepseek-flash / any compatible model."""

    def __init__(self, get_cfg_fn: Any) -> None:
        self._get_cfg = get_cfg_fn
        self._http = httpx.Client(
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
        )

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _build_params(self) -> tuple[str, str, str, float, int, float]:
        cfg, secrets = self._get_cfg()
        chat = cfg.get("chat_model", {})
        base_url = str(chat.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
        model = str(chat.get("model") or "deepseek-flash").strip()
        api_key = str(secrets.get("chat_api_key") or "").strip()
        temperature = float(chat.get("temperature", 0.75))
        max_tokens = int(chat.get("max_tokens", 220))
        timeout_sec = float(chat.get("timeout_sec", 30))
        return base_url, model, api_key, temperature, max_tokens, timeout_sec

    def _post_chat_completion(
        self,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 30.0,
        json_mode: bool = False,
        extra_opts: dict[str, Any] | None = None,
    ) -> tuple[int, str, str, str]:
        """Unified HTTP POST supporting both OpenAI-compatible and Google Vertex AI / Gemini native REST.

        Returns (status_code, content_text, reasoning_text, raw_error_snippet).
        """
        if is_gemini_native_url(base_url):
            url, headers = resolve_gemini_request(base_url, model, api_key)
            payload = convert_openai_messages_to_gemini_payload(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=json_mode,
                model=model,
            )
            resp = self._http.post(url, headers=headers, json=payload, timeout=timeout_sec)
            if resp.status_code == 400:
                gen_cfg = payload.get("generationConfig")
                if isinstance(gen_cfg, dict) and ("responseMimeType" in gen_cfg or "thinkingConfig" in gen_cfg):
                    if json_mode:
                        gen_cfg.pop("responseMimeType", None)
                    err_low = resp.text.lower()
                    if "thinking" in err_low:
                        tc = gen_cfg.get("thinkingConfig")
                        if isinstance(tc, dict) and tc.get("thinkingLevel") == "MINIMAL":
                            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
                            gen_cfg["maxOutputTokens"] = max(int(gen_cfg.get("maxOutputTokens") or 0), 2048)
                        else:
                            gen_cfg.pop("thinkingConfig", None)
                    resp = self._http.post(url, headers=headers, json=payload, timeout=timeout_sec)
                    if resp.status_code == 400 and "thinking" in resp.text.lower() and "thinkingConfig" in gen_cfg:
                        gen_cfg.pop("thinkingConfig", None)
                        resp = self._http.post(url, headers=headers, json=payload, timeout=timeout_sec)
            if resp.status_code >= 400:
                return resp.status_code, "", "", resp.text[:220].replace("\n", " ")
            data = resp.json()
            content_text, thought_text, usage = _extract_gemini_response(data)
            record_usage(model, usage)
            return resp.status_code, content_text, thought_text, ""

        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if extra_opts:
            payload.update(extra_opts)

        resp = self._http.post(url, headers=headers, json=payload, timeout=timeout_sec)
        if resp.status_code == 400 and (extra_opts or json_mode):
            retry_payload = {
                k: v
                for k, v in payload.items()
                if k not in ("reasoning_effort", "thinking", "response_format")
            }
            resp = self._http.post(url, headers=headers, json=retry_payload, timeout=timeout_sec)
        if resp.status_code >= 400:
            return resp.status_code, "", "", resp.text[:220].replace("\n", " ")
        data = resp.json()
        record_usage(model, data.get("usage"))
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        content_text, reasoning_text = _extract_message_content(msg)
        return resp.status_code, content_text, reasoning_text, ""

    def chat_with_action(
        self,
        messages: list[dict[str, str]],
        max_tokens_override: int | None = None,
        temperature_override: float | None = None,
        allow_skip_on_empty: bool = False,
    ) -> tuple[str | None, str, str]:
        """Send chat completion request and return (action, emotion, clean_reply) without raising."""
        base_url, model, api_key, temperature, max_tokens, timeout_sec = self._build_params()
        if not api_key:
            return (
                None,
                "委屈",
                "还没有填 API Key 呢！右键点我打开「设置」把密钥填好，或者写进 data/secrets.json，我就能陪你说话啦。",
            )

        eff_temp = temperature if temperature_override is None else temperature_override
        eff_max = max_tokens if max_tokens_override is None else max_tokens_override
        extra_opts: dict[str, Any] = {}
        model_low = model.lower()
        if model_low.startswith("glm-5"):
            eff_max = max(eff_max, 1024)
            extra_opts["reasoning_effort"] = "low"
        elif any(tag in model_low for tag in ("glm-4.6", "glm-4.5", "glm-4.1")):
            extra_opts["thinking"] = {"type": "disabled"}

        try:
            status, content, reasoning, detail = self._post_chat_completion(
                base_url,
                api_key,
                model,
                messages,
                temperature=eff_temp,
                max_tokens=eff_max,
                timeout_sec=timeout_sec,
                extra_opts=extra_opts or None,
            )
            if status in (401, 403):
                return None, "委屈", f"API Key 好像没通过认证（HTTP {status}），检查一下设置里的密钥、项目权限和 Base URL 吧。"
            if status == 429:
                return None, "委屈", "请求太快或者额度到上限了（429），稍微缓几秒再喊我～"
            if status >= 400:
                return None, "委屈", f"模型接口报错了（HTTP {status}）：{detail[:120]}"

            # Never leak raw internal reasoning_content into spoken dialogue!
            # If a thinking model exhausted max_tokens before emitting final content:
            # - passive ambient/game events silently skip;
            # - interactive user turns retry once with a larger token budget.
            if not content:
                if allow_skip_on_empty:
                    return None, "跳过", ""
                if reasoning:
                    retry_max = max(eff_max * 2, 1024)
                    r_status, r_content, _, _ = self._post_chat_completion(
                        base_url,
                        api_key,
                        model,
                        messages,
                        temperature=eff_temp,
                        max_tokens=retry_max,
                        timeout_sec=timeout_sec,
                        extra_opts=extra_opts or None,
                    )
                    if r_status < 400 and r_content:
                        content = r_content
                if not content:
                    return None, "思考", "唔，刚才走神卡壳了一下，再说一遍嘛～"

            return parse_action_and_emotion(content)
        except httpx.TimeoutException:
            return None, "委屈", "刚刚等模型回话超时了，要不看下网络或代理是不是晃了一下？"
        except httpx.RequestError:
            return None, "委屈", "刚刚没连上模型接口，检查下网络或者代理开没开呀～"
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            return None, "委屈", "接口返回的数据格式有点奇怪，我没拆明白……检查下模型名和 Base URL 对不对吧。"

    def chat(
        self,
        messages: list[dict[str, str]],
        max_tokens_override: int | None = None,
        temperature_override: float | None = None,
    ) -> tuple[str, str]:
        """Send chat completion request and return (emotion, clean_reply) without raising."""
        _action, emotion, reply = self.chat_with_action(
            messages,
            max_tokens_override=max_tokens_override,
            temperature_override=temperature_override,
        )
        return emotion, reply

    def _resolve_vision_params(self) -> tuple[bool, str, str, str, int, float, str]:
        cfg, secrets = self._get_cfg()
        brain_mode = str(cfg.get("brain_mode") or "dual").strip().lower()
        vis = cfg.get("vision_model", {})
        chat = cfg.get("chat_model", {})
        if brain_mode == "single_multimodal":
            base_url = str(chat.get("base_url") or "").strip().rstrip("/")
            model = str(chat.get("model") or "").strip()
            vis_key = str(secrets.get("chat_api_key") or "").strip()
            max_tokens = int(vis.get("max_tokens", 1024))
            timeout_sec = float(chat.get("timeout_sec", 30))
            detail = str(vis.get("detail") or "high").strip()
            if detail not in ("low", "high", "auto"):
                detail = "high"
            return True, base_url, model, vis_key, max_tokens, timeout_sec, detail

        enabled = bool(vis.get("enabled", False))
        base_url = str(vis.get("base_url") or "").strip().rstrip("/")
        model = str(vis.get("model") or "").strip()
        vis_key = str(secrets.get("vision_api_key") or "").strip()
        chat_base = str(chat.get("base_url") or "").strip().rstrip("/")
        if not vis_key and base_url and chat_base and base_url == chat_base:
            vis_key = str(secrets.get("chat_api_key") or "").strip()
        max_tokens = int(vis.get("max_tokens", 1024))
        timeout_sec = float(vis.get("timeout_sec", 25))
        detail = str(vis.get("detail") or "low").strip()
        if detail not in ("low", "high", "auto"):
            detail = "low"
        return enabled, base_url, model, vis_key, max_tokens, timeout_sec, detail

    def is_vision_ready(self) -> tuple[bool, str]:
        """Return (ready, human_status) for the optional vision_model."""
        enabled, base_url, model, api_key, _, _, _ = self._resolve_vision_params()
        if not enabled:
            return False, "视觉眼未开启（可在「设置 → 大脑与视觉」勾选启用）"
        if not base_url or not model:
            return False, "视觉眼 Base URL 或模型名还没填好"
        if not api_key:
            return False, "视觉眼 API Key 还没填（可在「设置 → 大脑与视觉」填入）"
        return True, f"已就绪（{model}）"

    def describe_frame(
        self,
        jpeg_bytes: bytes,
        window_title: str = "",
        transcript_hint: str = "",
    ) -> tuple[bool, str]:
        """Use the lightweight vision_model to describe a video/screen frame objectively in 1-2 sentences."""
        ready, reason = self.is_vision_ready()
        if not ready:
            return False, reason
        if not jpeg_bytes:
            return False, "画面为空，没法看清哦。"

        _, base_url, model, api_key, max_tokens, timeout_sec, detail = self._resolve_vision_params()
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        hint_parts = []
        if window_title:
            hint_parts.append(f"窗口标题：《{window_title[:80]}》")
        if transcript_hint:
            hint_parts.append(f"刚听到的声音/台词：{transcript_hint[:100]}")
        hint_block = "\n".join(hint_parts)

        prompt_text = (
            "请用1～2句简短中文（75字以内）客观描述这张画面正在发生什么：\n"
            "优先描述正片画面主体、人物神态动作、场景变化与正片字幕；"
            "屏幕弹幕仅在有极突出且呼应主线剧情的 1 条时顺带提一句，不要堆砌照抄弹幕。\n"
            "不要角色扮演，也不要加主观评价。\n"
            + (f"{hint_block}\n" if hint_block else "")
        ).strip()

        model_low = model.lower()
        effective_max_tokens = max(max_tokens, 512)
        extra_opts: dict[str, Any] = {}
        if model_low.startswith("glm-5"):
            effective_max_tokens = max(max_tokens, 1024)
            extra_opts["reasoning_effort"] = "low"
        elif any(tag in model_low for tag in ("glm-4.6v", "glm-4.5v", "glm-4.1v")):
            extra_opts["thinking"] = {"type": "disabled"}

        mm_messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{b64}",
                            "detail": detail,
                        },
                    },
                ],
            }
        ]
        try:
            status, desc, reasoning, detail_err = self._post_chat_completion(
                base_url,
                api_key,
                model,
                mm_messages,
                temperature=0.2,
                max_tokens=effective_max_tokens,
                timeout_sec=timeout_sec,
                extra_opts=extra_opts,
            )
            if status in (401, 403):
                return False, f"视觉眼 API Key 认证失败（HTTP {status}），检查一下「大脑与视觉」设置吧。"
            if status == 429:
                return False, "视觉眼请求太快或额度上限了（429），稍微缓一下。"
            if status >= 400:
                return False, f"视觉眼接口报错（HTTP {status}）：{detail_err[:120]}"
            if not desc and reasoning:
                desc = _summarize_reasoning_fallback(reasoning, max_chars=120)
            if not desc:
                return False, "视觉眼这次没说出画面内容。"
            return True, desc
        except httpx.TimeoutException:
            return False, "视觉眼看图超时啦，网络可能波动了一下。"
        except httpx.RequestError:
            return False, "没连上视觉眼接口，检查下网络或 Base URL 吧。"
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            return False, "视觉眼返回格式有点奇怪，检查下模型名是否正确。"

    def comment_on_watch_frames(
        self,
        storyboard_jpeg: bytes,
        messages: list[dict[str, str]],
        frame_count: int = 3,
        temperature: float = 0.78,
    ) -> tuple[str, str]:
        """Directly send a chronological multi-frame storyboard + persona context to vision_model for 1-step commentary."""
        ready, _ = self.is_vision_ready()
        if not ready or not storyboard_jpeg or not messages:
            return "跳过", ""

        _, base_url, model, api_key, max_tokens, timeout_sec, detail = self._resolve_vision_params()
        b64 = base64.b64encode(storyboard_jpeg).decode("ascii")

        mm_messages: list[dict[str, Any]] = []
        for idx, m in enumerate(messages):
            if idx == len(messages) - 1 and m.get("role") == "user":
                mm_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": str(m.get("content") or "")},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{b64}",
                                    "detail": detail,
                                },
                            },
                        ],
                    }
                )
            else:
                mm_messages.append({"role": m.get("role", "user"), "content": str(m.get("content") or "")})

        model_low = model.lower()
        effective_max_tokens = max(max_tokens, 512)
        extra_opts: dict[str, Any] = {}
        if model_low.startswith("glm-5"):
            effective_max_tokens = max(max_tokens, 1024)
            extra_opts["reasoning_effort"] = "low"
        elif any(tag in model_low for tag in ("glm-4.6v", "glm-4.5v", "glm-4.1v")):
            extra_opts["thinking"] = {"type": "disabled"}

        try:
            v_timeout = max(timeout_sec, 25.0)
            status, content_text, _, _ = self._post_chat_completion(
                base_url,
                api_key,
                model,
                mm_messages,
                temperature=temperature,
                max_tokens=effective_max_tokens,
                timeout_sec=v_timeout,
                extra_opts=extra_opts,
            )
            if status >= 400 or not content_text:
                return "跳过", ""
            return parse_emotion_reply(content_text)
        except Exception:
            return "跳过", ""

    def _post_json_chat(
        self,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        temperature: float,
        max_tokens: int,
        timeout_sec: float,
        use_json_format: bool = True,
    ) -> str:
        """Send JSON-mode chat request with automatic fallback if provider rejects response_format."""
        status, content_text, _, _ = self._post_chat_completion(
            base_url,
            api_key,
            model,
            [{"role": "user", "content": prompt}],
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_sec=timeout_sec,
            json_mode=use_json_format,
        )
        if status >= 400:
            return ""
        return content_text

    def summarize_for_shared_context(
        self,
        turns: list[dict[str, str]],
        watch_title: str = "",
    ) -> tuple[str, list[str], str]:
        """Summarize recent desktop turns into (summary, topics, mood). Falls back cleanly without API."""
        if not turns:
            return "", [], "平静"
        clean_turns: list[tuple[str, str]] = []
        for t in turns[-16:]:
            txt = strip_emotion_prefix(str(t.get("content") or ""))
            if txt:
                clean_turns.append((str(t.get("role") or "user"), txt))
        if not clean_turns:
            return "", [], "平静"

        transcript = "\n".join(
            f"{'用户' if role == 'user' else '猫猫'}：{txt}" for role, txt in clean_turns
        )
        title_anchor = (
            f"当前陪看窗口标题锚点：《{watch_title[:80]}》（请优先以此确认当前影片/视频名，不要沿用历史旧片名）。\n"
            if (watch_title or "").strip()
            else ""
        )
        base_url, model, api_key, _, _, timeout_sec = self._build_params()
        if api_key:
            prompt = (
                "请把下面这段猫猫与用户的桌面陪伴/看视频记录浓缩为 1～2 句中文热记忆摘要（80字以内），"
                "并提取最多 3 个简短主题词和 1 个心情词。\n"
                "硬性规则：\n"
                "1. 陪伴对象必须固定写“用户”（例如“猫猫陪用户看《……》”），严禁把视频/电影角色名（如张鹏、丫丫等）或“主人”填进陪伴对象位置。\n"
                "2. 以正片剧情、主线台词和共同情绪为主，弹幕玩梗仅作轻度点缀。\n"
                "3. 对音频识别里可能听偏的具体数字/倒计时/百分比，请用自然模糊表述（如“倒计时”“关键读数”），避免把不确定的精确数字写进记忆。\n"
                "4. 严格返回单行合法 JSON，字符串内部请用中文引号“”而不要用英文双引号：\n"
                '{"summary": "...", "topics": ["..."], "mood": "..."}\n\n'
                f"{title_anchor}"
                f"{transcript}"
            )
            eff_timeout = min(max(timeout_sec, 25.0), 30.0)
            for attempt, use_jf in enumerate((True, False)):
                try:
                    raw = self._post_json_chat(
                        base_url,
                        api_key,
                        model,
                        prompt,
                        temperature=0.25 if attempt == 0 else 0.15,
                        max_tokens=420,
                        timeout_sec=eff_timeout,
                        use_json_format=use_jf,
                    )
                    parsed = _parse_json_object(raw)
                    if parsed:
                        summary = _sanitize_summary_subject(
                            strip_emotion_prefix(str(parsed.get("summary") or ""))
                        )
                        topics = [str(x).strip() for x in (parsed.get("topics") or []) if str(x).strip()]
                        mood = str(parsed.get("mood") or "轻松").strip()
                        if summary:
                            return summary, topics[:3], mood
                except Exception:
                    continue

        # Deterministic clean fallback (no raw emotion tags, sentence/punctuation-aware truncation)
        user_snippets = [txt for role, txt in clean_turns if role == "user"][-3:]
        if user_snippets:
            joined = "；".join(_smart_truncate(s, 28) for s in user_snippets)
            return _smart_truncate(f"猫猫与用户桌面闲聊提到了：{joined}", 92), ["桌面陪伴"], "轻松"
        assistant_snippets = [txt for role, txt in clean_turns if role == "assistant"][-2:]
        if assistant_snippets:
            joined = " ".join(_smart_truncate(s, 36) for s in assistant_snippets)
            prefix = f"猫猫陪用户看《{watch_title[:24]}》时聊到：" if (watch_title or "").strip() else "猫猫陪用户看视频时聊到："
            return _smart_truncate(f"{prefix}{joined}", 96), ["陪看视频"], "轻松"
        return "", [], "轻松"

    def compose_goodnight_diary(
        self,
        turns: list[dict[str, str]],
        existing_entry: dict[str, Any] | None = None,
    ) -> tuple[str, str, str, list[str]]:
        """Compose a warm first-person reflection for today's diary."""
        cfg, _ = self._get_cfg()
        persona = cfg.get("persona", {}) if isinstance(cfg.get("persona"), dict) else {}
        pet_name = str(persona.get("pet_name") or "猫猫").strip() or "猫猫"
        user_callname = str(persona.get("user_callname") or "").strip()
        user_label = user_callname or "用户"
        transcript = "\n".join(
            f"{user_label if t['role'] == 'user' else '我'}：{t['content']}" for t in turns[-24:]
        )
        base_url, model, api_key, _, _, timeout_sec = self._build_params()
        if api_key and transcript.strip():
            existing_hint = ""
            if existing_entry:
                existing_hint = (
                    f"\n今天已有日记标题《{existing_entry.get('title', '')}》，"
                    f"请写一段可直接追加在末尾的新增桌面陪伴回顾，不要重复前面写过的事。"
                )
            prompt = (
                f"你是{pet_name}，请用温柔真实的第一人称写一段今天的桌面相处日记（100～200字），"
                "避免流水账和套话。若对话片段中多为“我：”开头，说明是我们一起陪看视频时我讲的吐槽与感想，请结合看片内容自然写出共看感受。"
                f"{existing_hint}\n"
                '严格返回合法 JSON（正文里的引号请用中文引号“”或单引号，避免未转义双引号）：{"title": "...", "content": "...", "mood": "...", "tags": ["..."]}\n\n'
                f"今日对话与陪看片段：\n{transcript}"
            )
            try:
                raw = self._post_json_chat(
                    base_url,
                    api_key,
                    model,
                    prompt,
                    temperature=0.7,
                    max_tokens=650,
                    timeout_sec=min(timeout_sec, 25.0),
                )
                parsed = _parse_json_object(raw)
                if parsed:
                    title = str(parsed.get("title") or "").strip()
                    content = str(parsed.get("content") or "").strip()
                    mood = str(parsed.get("mood") or "温暖").strip()
                    tags = [str(x).strip() for x in (parsed.get("tags") or []) if str(x).strip()]
                    if content:
                        return title, content, mood, tags[:5]
            except Exception:
                pass

        user_lines = [t["content"] for t in turns if t["role"] == "user" and t.get("content", "").strip()][-5:]
        if user_lines:
            summary_body = "；".join(s[:35] for s in user_lines)
            return (
                "桌面陪伴的一天",
                f"今天在桌面上陪着他一起待着，聊了这些事：{summary_body}。道了晚安，祝今晚睡个好觉。",
                "温暖",
                ["桌面陪伴"],
            )
        watch_lines = [t["content"] for t in turns if t["role"] == "assistant" and t.get("content", "").strip()][-3:]
        if watch_lines:
            watch_body = "；".join(s[:40] for s in watch_lines)
            return (
                "并肩看视频的一天",
                f"今天蹲在桌面陪他一起看视频，一路吐槽和感叹了好多：{watch_body}。就这样安静又热闹地陪着他，挺开心的。",
                "开心",
                ["陪看视频", "桌面陪伴"],
            )
        return (
            "桌面陪伴的一天",
            "今天在桌面上静静陪着用户待了一会儿，哪怕不怎么说话也觉得很安心。",
            "温暖",
            ["桌面陪伴"],
        )


USAGE_FILE = Path(__file__).resolve().parent.parent / "data" / "usage.json"
_USAGE_LOCK = threading.Lock()


def load_usage_stats() -> dict[str, Any]:
    """Load local per-model token usage counters from data/usage.json."""
    with _USAGE_LOCK:
        if not USAGE_FILE.exists():
            return {}
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def reset_usage_stats() -> None:
    """Reset local token usage counters."""
    with _USAGE_LOCK:
        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = USAGE_FILE.with_suffix(".json.tmp")
            tmp_path.write_text("{}\n", encoding="utf-8")
            os.replace(tmp_path, USAGE_FILE)
        except Exception:
            pass


def record_usage(model_name: str, usage: dict[str, Any] | None) -> None:
    """Accumulate call count and token usage for a model in data/usage.json atomically."""
    if not model_name:
        return
    u = usage if isinstance(usage, dict) else {}
    p_tok = int(u.get("prompt_tokens", u.get("input_tokens", 0)) or 0)
    c_tok = int(u.get("completion_tokens", u.get("output_tokens", 0)) or 0)
    t_tok = int(u.get("total_tokens", 0) or (p_tok + c_tok))
    with _USAGE_LOCK:
        stats: dict[str, Any] = {}
        if USAGE_FILE.exists():
            try:
                loaded = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    stats = loaded
            except Exception:
                stats = {}
        entry = stats.setdefault(
            model_name,
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        entry["calls"] = int(entry.get("calls", 0)) + 1
        entry["prompt_tokens"] = int(entry.get("prompt_tokens", 0)) + p_tok
        entry["completion_tokens"] = int(entry.get("completion_tokens", 0)) + c_tok
        entry["total_tokens"] = int(entry.get("total_tokens", 0)) + t_tok
        entry["last_used"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = USAGE_FILE.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, USAGE_FILE)
        except Exception:
            pass


def _detect_provider_meta(base_url: str) -> tuple[str, str, str]:
    """Return (provider_id, provider_label, billing_console_url)."""
    raw = (base_url or "").strip()
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") or host.startswith("192.168.") or host.startswith("10."):
        port = parsed.port
        if port == 11434:
            return "local", "本地 Ollama", ""
        if port == 1234:
            return "local", "本地 LM Studio", ""
        return "local", "本地服务", ""
    if "api.deepseek.com" in host or host.endswith("deepseek.com"):
        return "deepseek", "DeepSeek", "https://platform.deepseek.com/usage"
    if "openrouter.ai" in host:
        return "openrouter", "OpenRouter", "https://openrouter.ai/credits"
    if "siliconflow.cn" in host:
        return "siliconflow_cn", "硅基流动", "https://cloud.siliconflow.cn/expensebill"
    if "siliconflow.com" in host:
        return "siliconflow_com", "SiliconFlow", "https://cloud.siliconflow.com/expensebill"
    if "moonshot.cn" in host:
        return "moonshot_cn", "月之暗面 Kimi", "https://platform.moonshot.cn/console/account"
    if "moonshot.ai" in host:
        return "moonshot_ai", "Moonshot Global", "https://platform.moonshot.ai/console/account"
    if "bigmodel.cn" in host:
        return "bigmodel", "智谱 GLM", "https://open.bigmodel.cn/finance-center/finance/overview"
    if "dashscope.aliyuncs.com" in host:
        return "dashscope", "通义千问·百炼", "https://bailian.console.aliyun.com/"
    if "api.openai.com" in host:
        return "openai", "OpenAI", "https://platform.openai.com/settings/organization/billing/overview"
    if "aiplatform.googleapis.com" in host:
        return "vertex", "Google Vertex AI", "https://console.cloud.google.com/billing"
    if "generativelanguage.googleapis.com" in host:
        return "gemini", "Google Gemini", "https://aistudio.google.com/spend"
    return "custom", host or "自定义服务商", ""


def query_provider_balance_detail(base_url: str, api_key: str) -> dict[str, str]:
    """Query remaining balance/status across supported providers and return structured UI info."""
    raw_url = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    pid, plabel, console_url = _detect_provider_meta(raw_url)
    res: dict[str, str] = {
        "provider": plabel,
        "text": "",
        "level": "muted",
        "console_url": console_url,
    }

    if not raw_url:
        res["text"] = "未填 Base URL"
        res["level"] = "warn"
        return res

    # Local Ollama / LM Studio: ping /models instead of billing
    if pid == "local":
        try:
            with httpx.Client(timeout=2.5) as client:
                resp = client.get(f"{raw_url}/models")
            if resp.status_code < 400:
                res["text"] = "本地免费 · 服务在线"
                res["level"] = "free"
            else:
                res["text"] = f"本地服务返回 HTTP {resp.status_code}"
                res["level"] = "warn"
        except Exception:
            res["text"] = "本地免费 · 未检测到运行"
            res["level"] = "warn"
        return res

    if not key:
        res["text"] = "未填写 API Key"
        res["level"] = "warn"
        return res

    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

    try:
        if pid == "deepseek":
            with httpx.Client(timeout=8.0) as client:
                resp = client.get("https://api.deepseek.com/user/balance", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                infos = data.get("balance_infos") or []
                if infos:
                    parts = [
                        f"{i.get('currency', 'CNY')} {i.get('total_balance', '?')}（赠金 {i.get('granted_balance', '0')}）"
                        for i in infos
                    ]
                    res["text"] = " / ".join(parts)
                    res["level"] = "ok" if data.get("is_available", True) else "warn"
                else:
                    res["text"] = "账户可用" if data.get("is_available") else "余额不足"
                    res["level"] = "ok" if data.get("is_available") else "warn"
                return res
            res["text"] = f"查询失败（HTTP {resp.status_code}）"
            res["level"] = "warn"
            return res

        if pid == "openrouter":
            with httpx.Client(timeout=8.0) as client:
                resp = client.get("https://openrouter.ai/api/v1/credits", headers=headers)
            if resp.status_code == 200:
                d = (resp.json() or {}).get("data") or {}
                total = float(d.get("total_credits", 0) or 0)
                used = float(d.get("total_usage", 0) or 0)
                rem = max(0.0, total - used)
                res["text"] = f"剩余 ${rem:.4f}（已用 ${used:.4f} / 总额 ${total:.4f}）"
                res["level"] = "ok" if rem > 0 else "warn"
                return res
            res["text"] = f"查询失败（HTTP {resp.status_code}）"
            res["level"] = "warn"
            return res

        if pid in ("siliconflow_cn", "siliconflow_com"):
            sf_host = "api.siliconflow.cn" if pid == "siliconflow_cn" else "api.siliconflow.com"
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(f"https://{sf_host}/v1/user/info", headers=headers)
            if resp.status_code == 200:
                d = (resp.json() or {}).get("data") or {}
                total = d.get("totalBalance", d.get("balance", "?"))
                charge = d.get("chargeBalance", "0")
                gift = d.get("balance", "0")
                res["text"] = f"¥{total}（充值 ¥{charge} + 赠金 ¥{gift}）"
                res["level"] = "ok"
                return res
            res["text"] = f"查询失败（HTTP {resp.status_code}，可点右侧进控制台）"
            res["level"] = "warn"
            return res

        if pid in ("moonshot_cn", "moonshot_ai"):
            ms_host = "api.moonshot.cn" if pid == "moonshot_cn" else "api.moonshot.ai"
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(f"https://{ms_host}/v1/users/me/balance", headers=headers)
            if resp.status_code == 200:
                d = (resp.json() or {}).get("data") or {}
                avail = float(d.get("available_balance", 0) or 0)
                cash = float(d.get("cash_balance", 0) or 0)
                voucher = float(d.get("voucher_balance", 0) or 0)
                res["text"] = f"¥{avail:.2f}（现金 ¥{cash:.2f} + 券 ¥{voucher:.2f}）"
                res["level"] = "ok" if avail > 0 else "warn"
                return res
            res["text"] = f"查询失败（HTTP {resp.status_code}）"
            res["level"] = "warn"
            return res

        if pid in ("bigmodel", "dashscope", "openai", "gemini", "vertex"):
            hints = {
                "bigmodel": "平台未公开 Key 查余额接口（Flash 免费 · 右侧可进控制台）",
                "dashscope": "推理 Key 无账单权限（右侧可直达百炼控制台）",
                "openai": "官方推理 Key 不开放余额接口（右侧可进控制台）",
                "gemini": "官方 Key 不开放余额接口（右侧可进控制台）",
                "vertex": "Google Cloud 赠金/账单请在右侧控制台查看（本地照常统计用量）",
            }
            res["text"] = hints[pid]
            res["level"] = "muted"
            return res

        # Generic OneAPI / NewAPI relay fallback probe
        parsed = urlparse(raw_url)
        if parsed.scheme and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            with httpx.Client(timeout=6.0) as client:
                sub_resp = client.get(f"{origin}/v1/dashboard/billing/subscription", headers=headers)
                if sub_resp.status_code == 200:
                    sub = sub_resp.json() or {}
                    if "hard_limit_usd" in sub:
                        hard = float(sub.get("hard_limit_usd", 0) or 0)
                        end_dt = datetime.now() + timedelta(days=1)
                        start_dt = end_dt - timedelta(days=99)
                        usage_resp = client.get(
                            f"{origin}/v1/dashboard/billing/usage",
                            headers=headers,
                            params={
                                "start_date": start_dt.strftime("%Y-%m-%d"),
                                "end_date": end_dt.strftime("%Y-%m-%d"),
                            },
                        )
                        used_usd = 0.0
                        if usage_resp.status_code == 200:
                            used_usd = float((usage_resp.json() or {}).get("total_usage", 0) or 0) / 100.0
                        rem_usd = max(0.0, hard - used_usd)
                        res["text"] = f"中转站剩余 ${rem_usd:.2f}（已用 ${used_usd:.2f} / 总额 ${hard:.2f}）"
                        res["level"] = "ok" if rem_usd > 0 else "warn"
                        return res
    except Exception as exc:
        res["text"] = f"查询网络异常（{exc.__class__.__name__}）"
        res["level"] = "warn"
        return res

    res["text"] = "该服务商暂不支持自动查余额（仅统计本地用量）"
    res["level"] = "muted"
    return res


def query_provider_balance(base_url: str, api_key: str) -> str:
    """Backward-compatible text wrapper for query_provider_balance_detail."""
    detail = query_provider_balance_detail(base_url, api_key)
    return f"{detail['provider']}：{detail['text']}"


def test_llm_endpoint(base_url: str, model: str, api_key: str, label: str = "模型") -> tuple[str, str]:
    """Probe OpenAI-compatible or Vertex AI / Gemini native endpoint and return (kind, message)."""
    clean_url = (base_url or "").strip().rstrip("/")
    clean_model = (model or "").strip()
    clean_key = (api_key or "").strip()
    t0 = time.monotonic()
    try:
        if is_gemini_native_url(clean_url):
            endpoint, headers = resolve_gemini_request(clean_url, clean_model, clean_key)
            payload = convert_openai_messages_to_gemini_payload(
                [{"role": "user", "content": "hi"}],
                max_tokens=16,
                model=clean_model,
            )
            with httpx.Client(timeout=14.0) as client:
                resp = client.post(endpoint, headers=headers, json=payload)
                if resp.status_code == 400 and "thinking" in resp.text.lower():
                    gen_cfg = payload.get("generationConfig")
                    if isinstance(gen_cfg, dict) and "thinkingConfig" in gen_cfg:
                        if gen_cfg["thinkingConfig"].get("thinkingLevel") == "MINIMAL":
                            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
                            gen_cfg["maxOutputTokens"] = max(int(gen_cfg.get("maxOutputTokens") or 0), 2048)
                        else:
                            gen_cfg.pop("thinkingConfig", None)
                        resp = client.post(endpoint, headers=headers, json=payload)
            proto = "Vertex AI / Gemini 原生"
        else:
            headers = {"Content-Type": "application/json"}
            if clean_key:
                headers["Authorization"] = f"Bearer {clean_key}"
            payload = {
                "model": clean_model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
            }
            with httpx.Client(timeout=12.0) as client:
                resp = client.post(f"{clean_url}/chat/completions", headers=headers, json=payload)
            proto = "OpenAI 兼容"
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code < 400:
            return "info", f"✅ {label}连接成功！\n\n协议：{proto}\n模型：{clean_model}\n耗时：{ms} ms"
        if resp.status_code in (401, 403):
            snippet = resp.text.strip().replace("\n", " ")[:160]
            return "warn", f"❌ 鉴权或权限失败（HTTP {resp.status_code}）：请检查 {label} API Key、项目账单绑定或区域权限。\n{snippet}"
        if resp.status_code == 404:
            return "warn", f"❌ 接口或模型不存在（HTTP 404）：请核对 Base URL 和模型名 `{clean_model}`。"
        snippet = resp.text.strip().replace("\n", " ")[:180]
        return "warn", f"❌ 返回异常（HTTP {resp.status_code}）：\n{snippet}"
    except httpx.TimeoutException:
        return "warn", "❌ 请求超时（>14s），请检查网络或代理设置。"
    except Exception as exc:
        return "warn", f"❌ 连接失败（{exc.__class__.__name__}）：{exc}"


def fetch_llm_models(base_url: str, api_key: str) -> tuple[str, Any]:
    """Fetch model IDs from OpenAI-compatible /models or return curated Gemini list for Vertex AI."""
    clean_url = (base_url or "").strip().rstrip("/")
    clean_key = (api_key or "").strip()
    try:
        if is_gemini_native_url(clean_url):
            parsed = urlparse(clean_url if "://" in clean_url else f"https://{clean_url}")
            host = (parsed.hostname or "").lower()
            if "aiplatform.googleapis.com" in host:
                list_url = "https://aiplatform.googleapis.com/v1beta1/publishers/google/models?pageSize=200"
                with httpx.Client(timeout=10.0) as client:
                    resp = client.get(list_url, headers=build_gemini_headers(clean_key))
                if resp.status_code < 400:
                    raw_models = resp.json().get("publisherModels") or resp.json().get("models") or []
                    skip_tags = ("tts", "transcribe", "embedding", "image", "live-translate", "nano-banana", "native-audio")
                    ids = sorted(
                        {
                            str(m.get("name") or "").split("/")[-1].strip()
                            for m in raw_models
                            if isinstance(m, dict)
                            and "gemini" in str(m.get("name") or "").lower()
                            and not any(t in str(m.get("name") or "").lower() for t in skip_tags)
                        },
                        reverse=True,
                    )
                    if ids:
                        return "ok", ids
                return "ok", list(VERTEX_COMMON_MODELS)
            if "generativelanguage.googleapis.com" in host:
                prefix = clean_url if parsed.path.rstrip("/") else f"{clean_url}/v1beta"
                models_url = prefix if prefix.endswith("/models") else f"{prefix}/models"
                with httpx.Client(timeout=8.0) as client:
                    resp = client.get(models_url, headers=build_gemini_headers(clean_key))
                if resp.status_code < 400:
                    raw_models = resp.json().get("models") or []
                    ids = sorted(
                        {
                            str(m.get("name") or "").replace("models/", "").strip()
                            for m in raw_models
                            if isinstance(m, dict) and "gemini" in str(m.get("name") or "").lower()
                        }
                    )
                    if ids:
                        return "ok", ids
            return "ok", list(VERTEX_COMMON_MODELS)

        with httpx.Client(timeout=8.0) as client:
            resp = client.get(
                f"{clean_url}/models",
                headers={"Authorization": f"Bearer {clean_key}"},
            )
        if resp.status_code >= 400:
            return "warn", f"接口返回 HTTP {resp.status_code}：\n{resp.text[:200]}"
        data = resp.json().get("data") or []
        ids = sorted({str(item.get("id") or "").strip() for item in data if item.get("id")})
        if not ids:
            return "info", "接口返回了空的模型列表。"
        return "ok", ids
    except Exception as exc:
        return "warn", f"拉取模型列表出错：{exc}"
