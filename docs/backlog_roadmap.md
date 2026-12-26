# 猫猫桌宠 · 后续迭代待办清单（Backlog Roadmap）

> 创建日期：2026-12-20  
> 用途：集中记录已确认、等有空逐步落地的优化与开源/对外分享友好化改进项。完成后直接勾选并补充验证记录。

---

## P0 · 阻断级（不改别人拿去会直接报错或打字误触）

### 1. 去 `F:\Antigravity\...` 绝对路径硬编码
- [x] **`run_pet.bat` 改相对路径**：使用 `cd /d "%~dp0"` 启动 `.venv`，兼容任意盘符和目录，并在 `.venv` 缺失时输出建环境提示。
- [x] **STT 模型目录相对化**：`core/config.py` 与 `audio/stt.py` 中的 `sensevoice` / `whisper` 默认路径改为相对 `PROJECT_ROOT / "models"`（同时清理 `tools/convert_greenscreen_webp.py` 个人路径）。
- [x] **默认记忆目录本地化**：`core/config.py` 与 `main.py` 默认使用自带的 `data/memory/`（自动创建目录，不再强依赖 `F:\Antigravity\global-memory-data`），设置页新增「挂载外部共享记忆目录」可选开关并自动兼容本机已有配置。

### 2. 依赖清单与首次启动引导
- [x] **补齐 `requirements.txt` 与环境说明**：区分最小运行依赖与可选本地 STT 依赖，并提供 `tools/download_sensevoice.py` 一键下载脚本。
- [x] **无 Key / 无语音包优雅降级**：无 Key 启动气泡引导打开设置页，缺失 `sherpa-onnx` 或本地模型时直接给出友好中文提示（不空等、不崩溃）。

### 3. 去鼠标侧键 `B4=;` / `B5='` 误触默认值与文案
- [x] **通用安全默认热键**：将默认 `;` 和 `'` 改为 `F8` / `F9`，避免新用户正常打字误触录音/抓屏（本机已有 `data/config.json` 配置自动保留不受影响）。
- [x] **动态文案**：`main.py`、`app/pet_window.py`、`core/proactive.py` 中去掉写死的“侧键 B4/B5”，改为动态显示用户当前配置的键名。

---

## P1 · 核心架构与扩展性升级

### 4. 大脑架构模式切换（单多模态全包 vs 双模型分离）
- [x] **设置页增加切换选项 / 快捷切换键**
  - **模式 A（现有默认）**：独立轻量视觉眼 + 纯语言主脑（如 `glm-5.3-flash` 看图 + `deepseek-flash` 主脑对话）。
  - **模式 B（单多模态全包）**：仅配置一个支持图片输入的多模态模型，陪看截图与抓屏提问直接带图送给主脑，省去双份 API Key 与中转描述步骤。
  - **涉及模块**：`core/config.py`（增加 `brain_mode`）、`core/llm_client.py`、`vision/watch_session.py`、`app/pet_window.py`。

### 5. 多路 TTS 接入扩展口子（本地部署 & 第三方语音 API）
- [x] **抽象统一 TTS Provider 配置与回退链**
  - **本地自建部署口子**：兼容 OpenAI `/v1/audio/speech` 标准接口或本地 HTTP 端点（方便接本地 Qwen3-TTS / IndexTTS2 / GPT-SoVITS / CosyVoice，支持无鉴权或自定义 Token）。
  - **第三方云端语音 API 口子**：设置页支持自定义 `Base URL`、`API Key`、`Model`、`Voice`，统一回退链：`本地口头禅缓存 -> 当前选中 Provider -> Edge-TTS 自动兜底`。
  - **涉及模块**：`core/config.py`、`audio/tts.py`、`app/pet_window.py`。

### 6. 角色身份、称呼与个人向规则去专属化
- [x] **自定义身份与人设**：设置页支持修改「桌宠名字 / 对你的称呼 / 人设提示词」，内置一份通用默认 `soul_anchor.md` 模板；日记提示词与兜底模板中将固定的“他”改为中性“你/用户”或读取用户自填称呼。
- [x] **热词与纠偏开关默认化**：`audio/stt.py` 中的 `fix_callname_mama`（开头“妈妈”强改“猫猫”）对外默认关闭；个人热词（如 `三角州=三角洲`）移到可选示例或留空。
- [x] **游戏隐身名单与启动器扩展**：设置页增加可视化增删全屏游戏隐身进程；`core/daily_voice.py` 补全常见启动器（如米哈游 / 战网 / Ubisoft 等）；日常台词提供不含“侧键”字样的通用版。

### 7. 自定义陪伴档位（逐项调节各类语音触发频率）
- [x] **在 `静默 / 克制 / 话痨` 之外新增第 4 档「自定义（`custom`）」**
  - **可逐项调节**：切场景停留门槛、同场景首次/后续久留间隔、无场景静置随口间隔（最小/最大随机区间）、放视频邀请冷却、发呆 AFK 触发时长、通用随口 / 深夜叠加概率。
  - **按场景开关**：允许在设置页为 11 个日常语音场景分别勾选启用或静音。
  - **涉及模块**：`core/config.py`、`core/proactive.py`、`core/daily_voice.py`、`app/pet_window.py`（设置页新增自定义档位面板）、`app/tray.py`。

---

## P2 · 文档教程与产品化收尾

### 8. 云服务器语音部署保姆级教程（以 Colab 为例）
- [x] **编写 `docs/cloud_voice_guide.md` 并在设置页增加入口按钮**
  - 覆盖：上传 Notebook 与选择 GPU（L4 / T4 / A100）、离线批量包路线（`catgirl_indextts2_colab.ipynb` → `sync_colab_voice.py --import-zip`）、实时在线服务路线（`catgirl_voice_colab.ipynb` → 配置 Secrets / ngrok / cloudflared）、常见坑排查（Python 3.13、`protobuf` 版本冲突、自动释放 GPU 省额度）。

### 9. 服务商预设、换皮规范与发布前脱敏
- [x] **设置页模型服务商预设下拉框**：DeepSeek / 智谱 GLM / 通义千问 / 硅基流动 / OpenRouter / 本地 Ollama·LM Studio，选完自动填好 `Base URL`。
- [x] **角色换皮 / 换声规范文档**：说明 `assets/webp_pools/`、`assets/phrase_cache/` 与 `assets/voice_pools/` 的目录与命名规则，方便其他人替换成自己的 OC 角色。
- [x] **发布前隐私脱敏检查**：核验 `.gitignore` 严格排除 `data/secrets.json`、`data/config.json`、`data/memory/`、`data/pet_sessions.db`、`data/temp_audio/`、`models/`、`assets/phrase_cache_backup_*/` 等个人文件。
- [x] **明确支持平台**：在 README 顶部注明「仅支持 Windows 10/11」（依赖 Win32 热键/窗口/点击穿透与 WASAPI 内录）。

---

## v1.1 · 趣味彩蛋与性能优化（v1.0 封版后迭代）

### 10. 炫彩猫猫隐藏彩蛋形态（方案 B 精简版）
- [ ] **触发机制**：高频聊天或连续互动攒满活跃度后，在站立态有概率触发“炫彩猫猫”变身彩蛋；持续一段时间（如 2～3 分钟）或闲置准备切坐姿前，自动倒放变身过渡回归普通形态。
- [ ] **资产控量（共 5 条）**：1 张炫彩配色锚点图 + 1 条 `普通 → 炫彩` 变身过渡（倒放变回）+ 1 条炫彩待机 + 2～3 个站立态专属差异彩蛋动作（仅限站立态，不污染坐姿/打盹池）。
- [ ] **内存友好**：炫彩池默认不随启动常驻内存，触发变身时按需异步解码，变回普通态后释放 `QPixmap` 缓存。

### 11. 动画池内存优化（按需加载 / LRU 缓存）
- [x] **优化 `AnimationPool` 常驻内存**：已改为目录只索引路径 + 按需解码 + 4 条上限 LRU 缓存 + 后台 `QImage` 预热 + 0fps 隐身自动裁剪至 1 条，实测启动耗时从 `8.73s` 降至 `0.33s`，内存从 `1,641 MB` 降至启动 `96 MB` / 稳态封顶 `~243 MB` / 游戏隐身 `~83 MB`。

### 12. 皮肤与游戏 Mod 扩展中心（零服务器成本稳妥方案）
- [ ] **皮肤本地导入与切换**：设置页新增「皮肤与扩展」页签，支持本地一键导入 `.zip` 皮肤包与多套皮肤切换（纯图片/音频资产，无代码执行风险）。
- [ ] **审核制在线扩展清单（`registry.json`）**：读取 GitHub 仓库维护的 `registry.json` 展示精选皮肤（支持软件内一键下载解压，走 Releases + 国内镜像）与官方/源码可审计的游戏 Mod（如《逃离鸭科夫》副驾驶 Mod，仅展示简介、兼容版本、风险提示并跳转 Release 页，绝不静默下发未知第三方 `.dll`）。
- [ ] **社区投稿入口**：不自建上传后端，设置页放「📤 投稿我的皮肤 / Mod」按钮，直达 GitHub Discussions / PR 投稿模板，人工审核安全与版权后再收录进 `registry.json`。

---

## 已完成记录
- 2026-12-20：Colab L4 + IndexTTS2 全量 100 条离线语音包（23 口头禅 + 11 场景 77 日常台词）已导入并接入桌宠秒播；戳戳语音池已扩展至白天 20 / 早晨 21 / 深夜 27 条（防连续重复）。
- 2026-12-22：站立互动池 15/15 毕业，修复说话动画截断与戳戳动作被覆盖 Bug，配置受惊/傲娇专属离线语音与 2 分钟分层冷却。
- 2026-12-23：坐姿陪伴池（6/6）、犯困打盹池（4/4）与站立池彩蛋 `stand_wink`（小小格温风 Wink）全部 0% 绿边、像素级锁地板线入库；站/坐/睡三大主池 + 4 条过渡共 31 个透明动态 WebP 全部就绪；并将 `app/animation_pool.py` 升级为按需解码 + 4 条 LRU 缓存 + 后台预热，启动 `8.73s → 0.33s`、内存 `1.64 GB → 96~243 MB`（0fps 隐身 `83 MB`）。
- 2026-12-24：窗口贴边特化池 `edge`（`edge_sit_dangle` 坐边晃小脚 + `edge_peek` 扒边偷看）全部 0% 绿边入库并在 `PetWindow` 接入 Win32 前台窗口顶边自动吸附模式（含 DPI 缩放换算、像素级基线对齐与水平拖拽记忆），全部 33 个透明动态 WebP 动画设计表 100% 毕业！
