# 猫猫桌宠 · 动画状态机与动作池设计表

> **适用项目**：`F:\Antigravity\projects\catgirl-pet`
> **生产流水线**：锚点静帧（9:16 竖屏纯绿幕，与 Google Flow 及现有素材完全对齐） → Google Flow 首尾帧 9:16 视频 → `tools/convert_greenscreen_webp.py` 转透明 WebP → 放入 `assets/webp_pools/`

---

## 一、整体架构（星型 + 链式过渡 + 窗口吸附特化）

```text
           [stand 站立互动池]  <──(交互/对话/戳一戳/道具彩蛋)
                 ▲    │
   sit→stand     │    │  stand→sit
                 │    ▼
            [sit 坐姿陪伴池]   <──(挂机 3~5min / 陪看 / 打游戏)
                 ▲    │
  sleep→sit      │    │  sit→sleep
                 │    ▼
           [sleep 犯困打盹池]  <──(深夜 22:30+ / 挂机 15min+)

   [edge 窗口/聊天框吸附特化]   <──(开启窗口/聊天框贴边模式时专用)
```

- **绝不直接生 `站 → 趴`**：拆成 `站 → 坐 → 打盹`，单段重心跨度小，动作自然不生硬。
- **任意池间跳转**：代码自动按图寻路串播过渡动画（例如从打盹被戳醒回站立：`sleep → sit → stand`）。

---

## 二、绿幕构图与防审核铁律（避坑必看）

1. **统一 `9:16` 竖屏画布 + 左右留宽纯绿安全边距（对齐 Google Flow 与已有素材）**：
   - 背景纯色 `#00FF00` 绿幕，无阴影、无反光、无渐变；
   - **不要用 1:1 喂给 Flow 9:16**（会被自动裁切左右边）；锚点图直接出 `9:16`，人物头身比例与脚底落点严格对齐现有 `待机.mp4`，靠**抱膝/侧坐/紧凑道具动作**避免超出左右边界。
2. **池内动作首尾帧严格锁死**：
   - 同一姿势池内，所有动作的**首帧 = 尾帧 = 该池锚点图**；
   - **道具互动动作（敲代码、啃小鱼干、喂猫等）**：统一采用**“从身后/兜里掏出道具 → 开心互动 → 顺手收回身后”**的闭环，保证结尾丝滑回到标准站姿，不出现道具凭空闪现/消失的穿帮！
3. **防审核安全词规范（重点针对打盹池）**：
   - ❌ 禁用：`lying down`、`prone`、`on stomach`、`spread out`、“趴在地上”
   - ✅ 改用：`sitting curled up hugging knees taking a cute nap`（抱膝蜷缩打盹）或 `leaning forward resting chin on folded arms like taking a nap at a desk, fully clothed, cute chibi anime style`（伏臂打盹）。

---

## 三、核心锚点静帧清单（4 张）

- [x] `anchor_stand.png` — 标准站姿（直接复用现有 `9:16` 站姿基准图，与已有的 `待机.mp4` / `动画1.mp4` / `猫耳微笑.mp4` 无缝兼容，零返工！）
- [x] `anchor_sit.png` — 标准坐姿（已对齐地板线：`pet-skin/anchors/anchor_sit.png`）
- [x] `anchor_sleep.png` — 标准打盹姿（已对齐地板线：`pet-skin/anchors/anchor_sleep.png`）
- [x] `anchor_edge` — 窗口/聊天框边缘吸附专用（已分别制作坐边晃小脚与扒边偷看两版独立 9:16 锚点静帧）

---

## 四、完整动作池清单（勾选追踪进度）

### 1. 🧍 站立互动池 `stand`（16 个 · 活跃/对话/道具彩蛋）

#### 基础与情绪互动（13 个）
- [x] `stand_idle` — 自然呼吸、眨眼、尾巴轻晃 *(已有 `待机.mp4`)*
- [x] `stand_smile` — 眯眼微笑、猫耳轻抖 *(已有 `Character_smiling_with_cat_ears` / `动画1.mp4`)*
- [x] `stand_wave` — 元气抬手挥挥、微微歪头 *(已转换：`assets/webp_pools/rotate/stand_wave.webp`)*
- [x] `stand_talk` — 轻快开口说话 + 自然小手势 *(已转换：`assets/webp_pools/speak/stand_talk.webp`)*
- [x] `stand_think` — 歪头食指点下巴、眼神上瞟思考 *(已转换：`assets/webp_pools/rotate/stand_think.webp`)*
- [x] `stand_proud` — 叉腰抬头小得意、轻点头 *(已转换：`assets/webp_pools/rotate/stand_proud.webp`)*
- [x] `stand_giggle` — 捂嘴偷笑、肩膀轻抖 *(已转换：`assets/webp_pools/rotate/stand_giggle.webp`)*
- [x] `stand_shock` — 突然一激灵、猫耳微炸 *(已转换：`assets/webp_pools/poke/stand_shock.webp`)*
- [x] `stand_pout` — 鼓腮帮子扭头小傲娇、尾巴轻甩 *(已转换：`assets/webp_pools/poke/stand_pout.webp`)*
- [x] `stand_cheer` — 举起小拳头元气打气 *(已转换双版：`assets/webp_pools/rotate/stand_cheer_1.webp` / `stand_cheer_2.webp`)*
- [x] `stand_stretch` — 举手舒展深呼吸 *(已转换：`assets/webp_pools/rotate/stand_stretch.webp`)*
- [x] `stand_bye` — 温柔挥手道别、轻轻眨眼 *(已转换：`assets/webp_pools/rotate/stand_bye.webp`)*
- [x] `stand_wink` — 小小格温风俏皮歪头叉腰比耶 Wink *(已转换：`assets/webp_pools/rotate/stand_wink.webp`)*

#### 道具互动彩蛋（3 个 · 首尾收回道具锁锚点！）
- [x] `stand_code` — **掏出迷你笔记本写代码**：从身后掏出小笔记本电脑单手托着快速敲键盘、猫耳专注轻抖，敲完满意点点头收回身后 *(已转换：`assets/webp_pools/rotate/stand_code.webp`)*
- [x] `stand_fish` — **吃小鱼干**：从兜里摸出一根香喷喷的小鱼干，开心咬一口、腮帮鼓鼓边嚼边晃尾巴，吃完舔舔嘴角恢复站姿 *(已转换：`assets/webp_pools/rotate/stand_fish.webp`)*
- [x] `stand_feed_cat` — **抱小橘猫贴贴**：小橘猫从画面外跑进来跳进怀里，猫猫双手捧着温柔抱抱贴贴后目送小猫跳下跑出画 *(已转换：`assets/webp_pools/rotate/stand_feed_cat.webp`)*

---

### 2. 🪑 坐姿陪伴池 `sit`（6 个 · 挂机 3~5min / 陪看 / 打游戏）
- [x] `sit_idle` — 安静侧坐/抱膝呼吸眨眼、尾巴绕身侧轻晃 *(已转换：`assets/webp_pools/sit_idle/sit_idle.webp`)*
- [x] `sit_watch` — 双手托腮歪头认真盯着屏幕看 *(已转换：`assets/webp_pools/sit_rotate/sit_watch.webp`)*
- [x] `sit_drink` — 捧起小杯子慢悠悠喝口水/奶茶再放下 *(已转换：`assets/webp_pools/sit_rotate/sit_drink.webp`)*
- [x] `sit_look_around` — 好奇左右张望、耳朵一动一动 *(已转换：`assets/webp_pools/sit_rotate/sit_look_around.webp`)*
- [x] `sit_cheer` — 坐着开心拍拍手、耳朵轻跳 *(已转换：`assets/webp_pools/sit_rotate/sit_cheer.webp`)*
- [x] `sit_snack` — 坐着美滋滋嚼小零食（小鱼干） *(已转换：`assets/webp_pools/sit_rotate/sit_snack.webp`)*

---

### 3. 😴 犯困打盹池 `sleep`（4 个 · 深夜 22:30+ / 长时间挂机）
- [x] `sleep_idle` — 抱膝或伏臂闭眼安稳打盹、呼吸慢起伏、尾巴轻垂 *(已转换：`assets/webp_pools/sleep_idle/sleep_idle.webp`)*
- [x] `sleep_yawn` — 小小打个哈欠、抬手揉眼睛 *(已转换：`assets/webp_pools/sleep_rotate/sleep_yawn.webp`)*
- [x] `sleep_nod` — 困得小鸡啄米点头，点一下猛地睁眼又眯回去 *(已转换：`assets/webp_pools/sleep_rotate/sleep_nod.webp`)*
- [x] `sleep_twitch` — 睡梦中猫耳轻轻抖两下、嘴角微扬 *(已转换：`assets/webp_pools/sleep_rotate/sleep_twitch.webp`)*

---

### 4. 🪟 窗口 / 聊天框吸附特化池 `edge`（2 个 · 专属贴边彩蛋 · 已全员毕业！）
- [x] `edge_sit_dangle` — 坐在聊天框/窗口顶边，双腿自然垂下来轻轻晃小脚、眨眼看你 *(已转换：`assets/webp_pools/edge/edge_sit_dangle.webp`，坐线基线 `240/340`)*
- [x] `edge_peek` — 双手扒在聊天框/窗口上沿，露半张脸和猫耳偷偷探头张望 *(已转换：`assets/webp_pools/edge/edge_peek.webp`，扒边底线 `172/340`)*

---

### 5. 🔄 池间过渡池 `transitions`（4 条核心）
- [x] `trans_stand_to_sit` — 标准站姿 → 弯膝轻巧坐下 *(已转换)*
- [x] `trans_sit_to_stand` — 标准坐姿 → 撑地轻巧起身站稳 *(已倒放转换验收)*
- [x] `trans_sit_to_sleep` — 标准坐姿 → 抱膝打盹 *(已转换)*
- [x] `trans_sleep_to_sit` — 打盹 → 坐直 *(已倒放转换验收)*

---

## 五、防审核通用提示词模板（Google Flow / 可灵首尾帧直接套用）

> **通用后缀（每条都带上）**：
> `solid bright chroma green background (#00FF00), flat even lighting, no cast shadow on background, full body centered with wide green margin on all four sides, consistent anime character design, smooth 2D/2.5D anime animation, clean outlines, fully clothed in original outfit`

- **示例 1（`stand_code` 掏电脑写代码）**：
  `The cute anime catgirl smoothly pulls a tiny glowing laptop from behind her back, holds it with one hand while typing enthusiastically with the other, her cat ears twitching with focus, smiles proudly, then tucks the laptop neatly back behind her back to return to the exact neutral standing pose. [通用后缀]`
- **示例 2（`stand_fish` 吃小鱼干）**：
  `The cute anime catgirl happily takes a small dried fish snack from her pocket, takes a delighted bite with puffed cheeks while her tail sways happily, finishes eating with a satisfied smile, and returns cleanly to the exact neutral standing pose. [通用后缀]`
- **示例 3（`trans_sit_to_sleep` 坐转打盹 · 100% 过审写法）**：
  `From a neat seated pose, the cute anime catgirl gently curls up hugging her knees and rests her cheek softly on her arms to take a cozy sleepy nap, closing her eyes peacefully while her tail curls around her. [通用后缀]`

---

## 六、推荐分批生成顺序（最快看到爽感！）

1. **第一批（最小状态机闭环 · 仅 7 项）**：先出 2 张新锚点图（`anchor_sit`、`anchor_sleep`）+ `sit_idle` + `sleep_idle` + 4 条过渡动画 → **立刻就能跑通“站 ↔ 坐 ↔ 打盹”无缝状态机！**
2. **第二批（最戳心的道具互动 & 常用表情）**：`stand_code`（敲代码）、`stand_fish`（吃小鱼干）、`stand_feed_cat`（喂猫）、`stand_talk`、`stand_think`、`stand_wave`。
3. **第三批（窗口吸附 & 全家桶补齐）**：`anchor_edge` + 2 条贴边动作 + 其余表情慢慢添砖加瓦。
