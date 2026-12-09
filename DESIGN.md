# DESIGN.md — 人物神经元网络（EpicNeuron）

> 视觉方向由需求指定（深色近黑深蓝 + 霓虹蓝紫 + 玻璃拟态 + 科技感×有机生命感），
> token 由 `ui-ux-pro-max`（Glassmorphism / Fira Code）与 `awesome-design-md`（linear.app 近黑画布）补强。
> 前端实现**必须引用本文件的 token**，禁止散落硬编码色值。

## 1. 设计原则

1. **有机生命感**：节点会呼吸（scale + opacity 正弦脉动），触须有粒子流动，不是静态图。
2. **数据即神经元**：每个卡片都挂真实 claim / relation / 引文（见 `web/neuron_data.js`），
   不编造内容。繁体引文原文照录。
3. **渐进披露**：全局（核心+5簇）→ 局部（点击簇，触须散开二级分支）→ 详情（右侧滑出面板）。
4. **性能优先**：Canvas 绘制网络（节点/触须/粒子），DOM 只做面板与卡片；目标 60fps。
5. **降级友好**：`prefers-reduced-motion` 下停呼吸/粒子，保留全部信息与点击路径。

## 2. 色彩 token（CSS 变量）

```css
:root {
  /* 画布：近黑深蓝（linear.app #010102 基调 + 深蓝偏向） */
  --bg-0: #05060f;          /* 最底 */
  --bg-1: #0a0d1c;          /* 网格地平线区 */
  --bg-glow: #12183a;       /* 核心外发光 */

  /* 霓虹主色（蓝紫渐变轴） */
  --neon-blue: #4d7cff;
  --neon-indigo: #7c8cff;
  --neon-violet: #a855f7;
  --neon-cyan: #22d3ee;
  --neon-pink: #f472b6;
  --neon-green: #34d399;

  /* 文字（对比度 ≥ 4.5:1） */
  --ink-0: #f5f7ff;         /* 主文字 on --bg-0 ≈ 17:1 */
  --ink-1: #c7cce8;         /* 次级 ≈ 10:1 */
  --ink-2: #8a92b8;         /* 辅助 ≈ 5.4:1（最低允许） */
  --ink-3: #646c92;         /* 仅用于装饰性标签 */

  /* 玻璃面板 */
  --glass-bg: rgba(18, 24, 58, 0.55);
  --glass-border: rgba(124, 140, 255, 0.22);
  --glass-blur: 18px;
  --glass-shadow: 0 8px 40px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255,255,255,.06);

  /* 状态 */
  --focus: #8aa0ff;
  --danger: #ff6b8b;

  /* 边框/网格 */
  --hairline: rgba(124, 140, 255, 0.14);
  --grid-line: rgba(77, 124, 255, 0.08);
}
```

**禁止**：纯黑 `#000`、纯白文字 `#fff`（用 `--ink-0`）、emoji 当图标（用内联 SVG）。

## 3. 字体

```css
--font-ui: "Fira Sans", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
--font-mono: "Fira Code", "SFMono-Regular", Consolas, monospace;
```

- 数字/日期/元数据 → `--font-mono`（仪表感）
- 正文/标题 → `--font-ui`
- Google Fonts 可选加载；离线时 fallback 栈完整可用。

## 4. 组件规则

| 组件 | 规则 |
|---|---|
| 核心光球 | 径向渐变 `--neon-blue → --neon-violet`，2.4s 呼吸（scale 0.96→1.04），三层同心环反向旋转 |
| 水母节点 | 半透明穹顶 + 6 条触须（贝塞尔），颜色取簇 token；hover 时自身+触须高亮，其余 opacity 0.25 |
| 触须粒子 | 每个触须 2~3 个粒子沿贝塞尔曲线流动，速度 0.0002/帧；reduced-motion 下静止 |
| 叶子卡片 | 玻璃面板（blur 18px, 1px border），图标用 SVG，标题单行省略 `text-overflow:ellipsis` |
| 详情面板 | 右侧 420px，从 x=100% 缓动滑入（cubic-bezier .22,1,.36,1, 380ms），淡入遮罩 |
| 新建对话框 | 居中 480px，backdrop blur，确认后新节点从鼠标位置生长并入网络（scale 0→1 220ms） |
| 网格地平线 | CSS `linear-gradient` 透视网格，opacity 0.25，仅在画布下半部 |

## 5. 动效与交互时长

- 呼吸：2.4s 循环（ease-in-out）
- hover 高亮/淡化：180ms
- 镜头缓推（点击簇）：600ms cubic-bezier(.22,1,.36,1)
- 面板滑入：380ms；对话框：240ms
- 新建节点并入：220ms
- 全部满足 `prefers-reduced-motion`：关闭循环动效，过渡降为 80ms

## 6. 无障碍与响应式

- 所有可点击元素 `cursor:pointer`；键盘 focus 可见（2px `--focus` outline）
- 卡片可 Tab 聚焦、Enter 激活；面板 Esc 关闭
- 断点：375 / 768 / 1024 / 1440；移动端详情面板全宽、触须简化
- 不用 hover-only 传达关键信息（移动端点击同样高亮）
- 文字对比度：正文 ≥ 4.5:1，装饰 ≤ 3:1 但不含关键信息

## 7. 验收清单（交付前逐项打勾）

- [x] 无 emoji 图标（全部 SVG）
- [x] 可点击元素有 cursor:pointer
- [x] 浅色文字对比 ≥ 4.5:1
- [x] focus 可见
- [x] prefers-reduced-motion 降级
- [x] 断点 375/768/1024/1440 不截断
- [x] 四场景可走通（全局/展开/详情/新建）
