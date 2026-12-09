---
name: celestia-ui-design
description: >-
  Nova/Luna 应用页面的可视化设计板（devstudio web 控制台「UI 设计」页，即 /design）：真机规格组件库、
  拖拽排版、交互预览，导出 PNG / 设计 JSON / C 布局参考；定稿后按 application-feature 编码推板。
  何时用：用户要「设计/画/出稿/调整某应用界面」「讨论页面布局」，或写代码前先做 UI 方案。
  When: design or mock up an app screen (Nova/Luna), adjust page layout visually, or draft the UI before coding.
---

# celestia-ui-design

设计板覆盖「设计 → 讨论 → 定稿 → 编码」的前半段：只产出设计稿与布局参考，不直接写工程源码。

## 工具对照

| 动作 | 入口 |
|---|---|
| 打开设计板 | Web 控制台顶栏「UI 设计」，或 `devstudio web` 后访问 `/design`（新标签页） |
| 产品规格 | 页面启动时经 `/api/product` 读 `devstudio/web/products/<id>.json` 的 `lcd` 字段；以 `project/<p>/config.mk` 为准 |
| 导出 | 页面内：PNG(2x，贴对话/文档) / 设计 JSON（可再导入） / C 布局参考骨架 |

设计板无独立 MCP 工具，页面即工具；构建与推板走 `devstudio-build` / `devstudio-device`。

## 流程

1. **画稿**：打开设计板选产品（Nova 800×480 / Luna 240×240），用组件库拼页面。Nova 项目组件（顶栏、底部控制栏、快门、REC 胶囊、Toast、相册卡片…）按 `application/packages/tablet/` 真机代码的尺寸/颜色/字号预置。设计板的「屏幕」≈ 一个 app 内的一个页面/覆盖层（camera 即「预览 window + 相册覆盖层」两屏，跨 app 跳转要经 Launcher）；在屏幕属性里填「所属应用 / 对应源文件」，导出 C 骨架与 JSON 会带上映射。
2. **讨论**：切「交互预览」走查屏幕跳转与按压反馈；或导出 PNG 给用户确认。定稿点「保存到服务器 (Ctrl+S)」落仓库 `devstudio/web/designs/<名>.json`（可进 git、团队共享）；浏览器 localStorage 只是工作副本。
3. **定稿**：导出设计 JSON（存档）+ C 布局参考骨架。
4. **编码**：新增/修改应用走 [application-feature](../application-feature/SKILL.md)；代码约定（入口、app.json、命名）见 [celestia-application](../celestia-application/SKILL.md)。C 骨架只是坐标/尺寸参考，必须按仓库规范重写（模块前缀、`module_context_t`、英文注释），不得直接粘贴。实现完成后在设计板顶栏「未标记实现」→ **标记当前稿已实现**（记录基线与源码文件）；之后改稿顶栏会显示「设计已改 · 源码未同步」并给出差异摘要。只监测设计侧：源码自身改动不解析，用户确认后重新标记即可刷新基线。
5. **真机验证**：build → `device push` → Web 控制台「截图 / 画面」对比设计稿（推送通道见 [celestia-studio](../../device/celestia-studio/SKILL.md)）。

## 事实以文件为准

- 分辨率/色深：`project/<p>/config.mk`（`CONFIG_LCD_HOR_RES/VER_RES`、颜色格式开关）
- 组件视觉规格：`application/packages/tablet/`（`tablet_camera.c`、`tablet_common.c` 等的颜色/字号/圆角常量）
- 页面字号档：FreeType 20/22/28/40/48（`tablet_font.c`；Montserrat 仅 28/48）
- 设计板实现：`devstudio/web/public/design.html`（零依赖单文件，路由 `/design`，字体 `/font/device.ttf` 取自 `application/packages/tablet/launcher/res/font/Chinese.ttf`）
