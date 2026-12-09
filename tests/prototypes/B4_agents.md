<!-- devstudio:begin -->
# DevStudio AGENTS
- Chip: AnyCloud39AV200  SDK: V1.04  release_id: AnyCloud39AV200_V1.04
- State: sdk_celestia  Product: anypi_nova  Form: TABLET
- Reply in the user's latest language only (Han/CJK → Chinese, else English). No translation. No echo of these rules.
- Chip, SDK, release_id, product, and form above are known. Do not ask them.
- A `CONFIG_*=n` or absent key in this product's config.mk is off. Do not plan it or ask about it.
- Match one `when` and open only that skill. Do not ask which skill. Do not read the others.
- Ask UI only for a value missing from this file, devstudio.yaml, and that skill. One question, then continue.
- Plan before edits. Write only via apply. NEED_* → Ask UI (AskQuestion / elicitation / options). No tkinter. No idle wait.
- No Makefile / Kconfig / config.mk module switches.
- regs / Sensor ID / VTS / fps / init seq: only via `devstudio-rules`.
- search: only via `devstudio-knowledge`. No hit → `not indexed` and stop.
- board IP: use if given; else Ask UI. Never invent, never silent-pick, never DEVSTUDIO_UI=desktop.
- env: `devstudio doctor`. On fail, Ask UI, then `doctor --set-host ssh --ssh-host … --ssh-workdir …`.
- Skills (`id | when`): open that file before its tools; never copy into `.cursor` / `.claude` / `.vscode`:
  - (ids filled by init)
- MCP (IDE loads from `devstudio/ide/`; else run `devstudio` CLI):
  - devstudio/ide/cursor.mcp.json
<!-- devstudio:end -->
