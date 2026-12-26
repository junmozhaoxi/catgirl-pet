# 角色换皮与换声规范文档

如果你想把桌宠替换成自己的原创角色（OC）或自定义音色，只需按以下目录与命名规范替换资产，无需修改核心代码。

---

## 一、动态形象替换（`assets/webp_pools/`）
桌宠采用透明背景动态 WebP（建议统一底部基线与画布高度，0% 绿边）：
- `assets/webp_pools/stand/`：站立互动池（如 `stand_idle.webp`、`stand_wave.webp` 等）
- `assets/webp_pools/sit/`：坐姿陪伴池（如 `sit_idle.webp`）
- `assets/webp_pools/sleep/`：犯困打盹池（如 `sleep_idle.webp`）
- `assets/webp_pools/edge/`：窗口顶边吸附池（`edge_sit_dangle.webp`、`edge_peek.webp`）
- `assets/webp_pools/transitions/`：池间过渡动画（`stand_to_sit.webp`、`sit_to_stand.webp` 等）

> 提示：可使用 `tools/convert_greenscreen_webp.py` 将绿幕视频批量抠像并转为透明动态 WebP。

---

## 二、离线口头禅与日常语音替换
- **口头禅缓存（`assets/phrase_cache/`）**：存放高频短句（如“收到”、“我在呢”）的 `.wav` / `.mp3` 文件，配合 `manifest.json` 映射文本与音频，命中即秒播。
- **日常场景语音池（`assets/voice_pools/`）**：存放 11 个日常场景的离线台词音频及 `manifest.json`（包含 `scene_id`、`phase`、`emotion`、`text`、`file`）。

---

## 三、人设与称呼自定义
打开桌宠「设置 → 角色与日记」即可直接修改：
- **桌宠名字**与**对你的称呼**
- **自定义人设提示词**（留空则读取记忆目录下的 `soul_anchor.md`）
- **日记存储位置**（支持跟随记忆目录、独立日记目录、或接入外部 Harness 的 `diary.json` / `diary.md`）
