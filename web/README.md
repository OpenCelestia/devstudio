# DevStudio web

PC 端完整页面（画面 / 文件 / 编译推送 / UI 设计）。设备通道仍是板上 `application/services/studio`（TCP 7777）。

```text
devstudio web [--port 8081] [--product anypi_nova] [--repo 仓库根]
```

需要 Node.js ≥ 18。启动后打开 `http://localhost:8081`。

| 能力 | 实现 |
|:-----|:-----|
| 连板 / 画面 / 截图 / 文件 / 重启 | `server.mjs` 长连接 Studio 7777（与 `devstudio device` 同协议） |
| 编译 / 打包 | `wsl_build.sh` → 仓库 `./build.sh`（与 CLI 同一套构建） |
| 推应用 | 页面推送走 Studio 协议；也可用 `devstudio device push` |
| UI 设计板 | `/design`（`public/design.html`，零依赖单文件）。Nova/Luna 画布 + 真机规格组件库，导出 PNG / 设计 JSON / C 布局参考；流程见 `celestia/application/celestia-ui-design/SKILL.md` |
| 设计稿持久化 | 设计板「保存到服务器」→ `designs/<名>.json`（`/api/designs` 增删查，可进 git）；浏览器 localStorage 仍是工作副本 |

设计板经 `/api/product` 读 `products/<id>.json` 的 `lcd` 字段取产品规格（以 `project/<p>/config.mk` 为准）；真机字体由 `/font/device.ttf` 从仓库 `application/` 树提供，缺失时页面回退系统字体。

本目录保留 UI + Node 服务；业务构建/设备协议与 DevStudio CLI 共用仓库与 7777，不另起一套设备逻辑。
