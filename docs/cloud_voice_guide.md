# 云服务器语音部署保姆级教程（以 Google Colab / 通用 GPU 服务器为例）

本指南帮助你在**任意 GPU 云服务器或算力平台**（Google Colab、AutoDL、魔搭 ModelScope、Kaggle、自建 Linux/Windows GPU 主机）上部署定制音色语音服务，并接入桌宠实时朗读或批量导出离线语音包。

---

## 一、先选适合你的路线

| 路线 | 适用场景 | 优点 | 桌宠端配置位置 |
| --- | --- | --- | --- |
| **路线 A：离线批量语音包** | 只想平时日常吐槽/口头禅用定制音色，聊天用 Edge-TTS | 跑一次永久本地秒播，平时 0 延迟、0 算力费 | 运行 `tools/sync_colab_voice.py --import-zip` |
| **路线 B：自建通用 `/tts` 云服务** | 在任意 GPU 服务器 / Colab 跑 Qwen3-TTS、IndexTTS2 等，聊天实时读 | 支持情绪参数、心跳保活与退出自动释放 GPU | 设置 → 语音与外观 → 选「自动」或「云服务器在线语音端点」 |
| **路线 C：OpenAI 兼容接口** | 已有 GPT-SoVITS / CosyVoice / Fish Speech 或第三方云端语音 API | 直接复用标准 `/v1/audio/speech`，无需写适配代码 | 设置 → 语音与外观 → 选「OpenAI 兼容 /v1/audio/speech」 |

---

## 二、桌宠云服务器接口协议规范（路线 B）

如果你想把任意 TTS 模型封装给桌宠使用，服务端只需暴露以下接口（仅 `/tts` 为必需，其余可选）：

- **`POST /tts`**（必需）
  - 请求头：`Content-Type: application/json`，若开启鉴权则携带 `Authorization: Bearer <你的Token>`
  - 请求体：`{"text": "要朗读的中文文本", "emotion": "开心"}`
  - 响应：`200 OK`，`Content-Type: audio/wav` 或 `audio/mpeg`，响应体为完整音频二进制流（长度 > 256 字节）
- **`POST /heartbeat`**（可选）：桌宠在线期间定时发送保活心跳
- **`POST /shutdown`**（可选）：桌宠退出且勾选「自动释放云服务器 GPU」时发送 `{"delay_sec": 45}`，服务端可延迟释放进程或关机省算力

---

## 三、通用 GPU 云服务器可直接运行的服务端代码（FastAPI + Qwen3-TTS）

适用于 **AutoDL / 魔搭 / 阿里云·腾讯云 GPU / 自建 Linux GPU 主机**（显存建议 ≥ 8 GB，Python 3.10~3.12）。

### 1. 安装依赖（推荐使用黄金兼容组合）
```bash
pip uninstall -y qwen-tts-hf
pip install faster-qwen3-tts==0.3.2 qwen-tts>=0.1.1 transformers==4.57.3 \
            fastapi uvicorn soundfile numpy
```

### 2. 保存为 `cloud_tts_server.py`
准备一段 **5~15 秒干净的参考干声** `ref.wav` 放在同目录，并把 `REF_TEXT` 改成该音频对应的准确台词：

```python
"""Minimal generic cloud TTS server compatible with catgirl-pet (/tts, /heartbeat, /shutdown)."""

from __future__ import annotations

import io
import os
import threading
import time
from typing import Optional

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

# ====== 1. 基本配置（可通过环境变量覆盖）======
REF_AUDIO = os.getenv("TTS_REF_AUDIO", "ref.wav")
REF_TEXT = os.getenv(
    "TTS_REF_TEXT",
    "早呀！我在桌面边蹲好啦。今天要是忙累了记得喝口水歇会儿～",
)
MODEL_ID = os.getenv("TTS_MODEL_ID", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
AUTH_TOKEN = os.getenv("TTS_AUTH_TOKEN", "").strip()  # 留空则不校验 Token
AUTO_EXIT_ON_SHUTDOWN = os.getenv("TTS_AUTO_EXIT", "0") == "1"

app = FastAPI(title="Catgirl Cloud TTS Server")
_infer_lock = threading.Lock()
_shutdown_timer: Optional[threading.Timer] = None
_model = None


def _load_model():
    global _model
    if _model is not None:
        return _model
    from faster_qwen3_tts import FasterQwen3TTS

    # 统一使用 bfloat16，避免部分老卡 float16 采样产生 NaN
    dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"[TTS] Loading {MODEL_ID} on {device} ({dtype}) ...")
    _model = FasterQwen3TTS.from_pretrained(MODEL_ID, device=device, dtype=dtype)
    print("[TTS] Model ready!")
    return _model


def _verify_auth(authorization: Optional[str]) -> None:
    if not AUTH_TOKEN:
        return
    expected = f"Bearer {AUTH_TOKEN}"
    if (authorization or "").strip() != expected:
        raise HTTPException(status_code=401, detail="Invalid token")


class TTSRequest(BaseModel):
    text: str
    emotion: str = "开心"


class ShutdownRequest(BaseModel):
    delay_sec: int = 45


@app.on_event("startup")
def _on_startup() -> None:
    if not os.path.exists(REF_AUDIO):
        raise FileNotFoundError(f"未找到参考音频：{REF_AUDIO}，请先上传 5~15 秒干声 WAV。")
    _load_model()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "model": MODEL_ID}


@app.post("/heartbeat")
def heartbeat(authorization: Optional[str] = Header(default=None)) -> dict:
    global _shutdown_timer
    _verify_auth(authorization)
    # 桌宠重新上线/发心跳时，自动取消待执行的延迟释放
    if _shutdown_timer is not None:
        _shutdown_timer.cancel()
        _shutdown_timer = None
    return {"ok": True, "ts": time.time()}


@app.post("/shutdown")
def shutdown(req: ShutdownRequest, authorization: Optional[str] = Header(default=None)) -> dict:
    global _shutdown_timer
    _verify_auth(authorization)
    if not AUTO_EXIT_ON_SHUTDOWN:
        return {"ok": True, "ignored": True}
    if _shutdown_timer is not None:
        _shutdown_timer.cancel()
    delay = max(0, int(req.delay_sec))
    _shutdown_timer = threading.Timer(delay, lambda: os._exit(0))
    _shutdown_timer.daemon = True
    _shutdown_timer.start()
    return {"ok": True, "scheduled_exit_sec": delay}


@app.post("/tts")
def synthesize(req: TTSRequest, authorization: Optional[str] = Header(default=None)) -> Response:
    _verify_auth(authorization)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty text")

    model = _load_model()
    with _infer_lock:
        # 不同版本的 faster-qwen3-tts 返回 (wavs, sr) 或 dict，这里做兼容提取
        result = model.generate_voice_clone(
            text=text,
            language="Chinese",
            ref_audio=REF_AUDIO,
            ref_text=REF_TEXT,
        )
    if isinstance(result, tuple) and len(result) == 2:
        wavs, sr = result
        audio = wavs[0] if isinstance(wavs, (list, tuple)) else wavs
    else:
        raise RuntimeError(f"Unexpected TTS output type: {type(result)}")

    audio_np = np.asarray(audio, dtype=np.float32).squeeze()
    buf = io.BytesIO()
    sf.write(buf, audio_np, int(sr), format="WAV")
    return Response(content=buf.getvalue(), media_type="audio/wav")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("TTS_PORT", "8000")))
```

> **提示**：如果你用的是 **GPT-SoVITS / CosyVoice / IndexTTS2**，只需把上面 `synthesize()` 里的模型推理两行替换成对应模型的合成函数，其余鉴权、心跳和 WAV 返回逻辑完全通用。

### 3. 启动服务与公网暴露
```bash
# 设置可选鉴权 Token 并启动（默认监听 8000 端口）
export TTS_AUTH_TOKEN="my-secret-token"
python cloud_tts_server.py
```

如果你的云服务器**已有公网 IP / 域名**，直接放行端口使用 `http://你的IP:8000/tts` 即可。  
如果云平台**没有直接公网端口**（如 Colab / AutoDL / 魔搭），可用免注册的 Cloudflare 临时隧道一键映射公网 HTTPS 地址：
```bash
# Linux 下载 cloudflared（只需执行一次）
wget -q -O cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x cloudflared

# 启动临时公网隧道，终端会打印一个 https://xxxx.trycloudflare.com 地址
./cloudflared tunnel --url http://127.0.0.1:8000
```

### 4. 用 `curl` 先测接口通不通
```bash
curl -X POST "https://你的公网域名/tts" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer my-secret-token" \
  -d '{"text":"测试一下云服务器语音是否正常","emotion":"开心"}' \
  --output test.wav
```
生成的 `test.wav` 能正常播放，就说明服务端完全 OK！

---

## 四、以 Google Colab 为例的现成 Notebook 一键跑法

仓库 `colab/` 目录里已经为你准备好了开箱即用的完整 Notebook（直接上传到 Google Colab 或兼容 Jupyter 的云 GPU 平台即可按步骤点运行）：

1. **实时语音 + 音色工坊 + 批量合成（Qwen3-TTS）**：`colab/catgirl_voice_colab.ipynb`
   - 打开 [Google Colab](https://colab.research.google.com/) → 「文件 → 上传笔记本」→ 选择 `colab/catgirl_voice_colab.ipynb`。
   - 点菜单「代码执行程序 → 更改运行时类型」选择 **L4 GPU**（也兼容 T4 / A100）。
   - 依次运行第 1 步（装环境）→ 第 2 步（试听选定音色母带）→ 第 4 步（批量导出离线语音包）或第 5 步（启动实时语音服务，复制 ngrok / cloudflared 给出的公网地址）。
2. **IndexTTS2 离线批量语音包**：`colab/catgirl_indextts2_colab.ipynb`
   - 跑完下载 `.zip` 语音包后，在桌宠项目根目录运行：
     ```powershell
     .\.venv\Scripts\python.exe tools\sync_colab_voice.py --import-zip "你的语音包路径.zip"
     ```

---

## 五、在桌宠设置页接入并试听

1. 右键桌宠 → **⚙️ 设置 → 语音与外观**。
2. **TTS 语音引擎**选「自动（云服务器优先，未连回退 Edge-TTS）」或「云服务器在线语音端点」。
3. 将公网地址填入 **云服务器定制语音 TTS**（例如 `https://xxxx.trycloudflare.com/tts`），如开启鉴权则填入 **云服务器 Token**。
4. 点击引擎旁的 **「🔊 试听一句」**，能听到定制音色即可点「保存」。

---

## 六、常见坑排查

- **`transformers` / `protobuf` 版本冲突**：按本教程锁定 `faster-qwen3-tts==0.3.2` 与 `transformers==4.57.3`；若云镜像报 `protobuf` 报错，执行 `pip install protobuf==3.20.3` 后重启内核。
- **T4 显卡出现 CUDA 断言错误 / NaN**：务必使用 `torch.bfloat16`（上方代码已默认开启），不要在 T4 上用 `float16`。
- **HTTP 401 鉴权失败**：核对桌宠「云服务器 Token」是否与服务端的 `TTS_AUTH_TOKEN` 完全一致。
- **连接超时或云端关机了怎么办**：桌宠默认会在超时或断连时**自动无缝切回零显存的 Edge-TTS**，不会卡死或静音。
