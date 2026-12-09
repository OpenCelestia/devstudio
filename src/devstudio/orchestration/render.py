import re
from pathlib import Path

from devstudio.orchestration.detect import Scan, chip_of
from devstudio.workspace import data_root

GROUPS = {
    "sdk_celestia": ["project", "knowledge", "rules", "source", "build", "device", "tune"],
    "sdk_customer_app": ["project", "knowledge", "rules", "source", "build"],
    "sdk_only": ["project", "knowledge", "rules", "build"],
}
# Skill bodies live in celestia/<layer>/<skill> and sdk/<scheme>/<skill>. init only writes their paths into AGENTS.md.
CELESTIA_SKILLS = [
    "celestia",
    "celestia-application",
    "celestia-framework",
    "celestia-hardware",
    "celestia-system-core",
    "celestia-aos-port",
    "celestia-project",
    "celestia-scripts",
    "celestia-debug",
    "celestia-studio",
    "celestia-third-party",
    "celestia-contributing",
    "git-gitee",
]
SKILLS = {
    "sdk_celestia": [
        "project-bootstrap",
        "application-feature",
        "celestia-ui-design",
        "cis-porting",
        "flash-porting",
        "build-triage",
        "tune-memory",
        "tune-cpu",
        "anyka-dev-mcp",
        *CELESTIA_SKILLS,
    ],
    "sdk_customer_app": ["hal-adapt", "cis-porting", "flash-porting", "build-triage", "anyka-dev-mcp"],
    "sdk_only": ["cis-porting", "flash-porting", "build-triage", "anyka-dev-mcp"],
}

# Omit from AGENTS.md unless the product/SDK matches. Skill files may still exist for cross-read.
_SKILL_REQUIRE_OS = {
    "celestia-aos-port": "aos",
}


def skills_for_scan(state: str, scan: Scan | None = None) -> list[str]:
    """Skill ids written into AGENTS for this state + product/SDK."""
    names = list(SKILLS[state])
    if scan is None:
        return names
    return [name for name in names if skill_supported(name, scan)]


def skill_supported(name: str, scan: Scan) -> bool:
    """False → do not list the skill in generated AGENTS.md for this product."""
    need_os = _SKILL_REQUIRE_OS.get(name)
    if need_os and (scan.os_name or "").lower() != need_os:
        return False
    return True


def tools_line(state: str) -> str:
    return " ".join(f"devstudio-{name}" for name in GROUPS[state])


def render_scan(scan: Scan, state: str | None, host: str, customer: dict | None = None, part: str = "full") -> str:
    lines = _header_lines(scan)
    if scan.blocked or not scan.sdks or (scan.mixed and state is None) or state is None or part == "header":
        return "\n".join(lines) + "\n"
    status = f"Suggested state: {state}"
    plan = _plan_lines(scan, state, host, customer)
    if part == "status":
        return "\n".join(lines + [status]) + "\n"
    if part == "plan":
        return "\n".join(plan) + "\n"
    return "\n".join(lines + [status, *plan]) + "\n"


def _header_lines(scan: Scan) -> list[str]:
    lines = [f"Scanning {scan.project}"]
    if not scan.sdks:
        if scan.blocked:
            lines.append(scan.blocked)
        return lines
    if len(scan.sdks) > 1 and scan.mixed:
        lines.append("Multiple chip SDKs found; pick one with --sdk:")
        for hit in scan.sdks:
            mark = "registered" if hit.registered else "unregistered"
            lines.append(f"  {hit.path}  {mark} {hit.release_id}")
        return lines
    hit = scan.sdks[0]
    mark = "registered" if hit.registered else "unregistered"
    lines.append(f"  Chip SDK     {_display_sdk(scan.project, hit.path)}     {mark} {hit.release_id}")
    if scan.blocked and not hit.registered:
        lines.append(scan.blocked)
        return lines
    present = [name for name, ok in scan.flags.items() if ok]
    missing = [name for name, ok in scan.flags.items() if not ok]
    if all(scan.flags.values()):
        lines.append("  Celestia     application/ framework/ hardware/ build.sh")
    elif present:
        lines.append("  Celestia     not found")
        lines.append("  Found: " + "  ".join(_flag_name(name) for name in present))
        lines.append("  Missing: " + "  ".join(_flag_name(name) for name in missing))
    else:
        lines.append("  Celestia     not found")
    if scan.product and scan.form_flag:
        lines.append(f"  Product      project/{scan.product} ({scan.form_flag}=y)")
    if scan.mixed:
        lines.append("Cannot determine state. Choose one:")
        lines.append("  1) sdk_celestia      2) sdk_customer_app      3) sdk_only")
    return lines


def _plan_lines(scan: Scan, state: str, host: str, customer: dict | None) -> list[str]:
    hit = scan.sdks[0]
    lines = [f"  Will enable: {tools_line(state)}", "  Skills: " + " ".join(skills_for_scan(state, scan))]
    if state == "sdk_celestia" and scan.form == "TABLET":
        lines.append(f"  Writable: application/packages/tablet/<id>/  hardware/**/hal/{hit.family}/")
        lines.append(f"  Build: ./build.sh --product-name {scan.product or '<product>'}   Host: {host}")
    elif state == "sdk_celestia":
        lines.append(f"  Writable: hardware/**/hal/{hit.family}/")
        lines.append(f"  Build: ./build.sh --product-name {scan.product or '<product>'}   Host: {host}")
    elif state == "sdk_customer_app" and customer:
        lines.append(f"  Writable: {customer['hal_out']}")
        lines.append(f"  Build: {customer['command']}   Host: {host}")
    elif state == "sdk_only":
        command = "make" if (hit.path / "Makefile").is_file() else "./auto_build.sh"
        lines.append(f"  Writable: data dir {data_root(scan.project) / 'tasks'}")
        lines.append(f"  Build: {command}   Host: {host}")
    return lines


def _flag_name(name: str) -> str:
    return name if name == "build.sh" else f"{name}/"


def _display_sdk(project, sdk: Path) -> str:
    try:
        relative = sdk.resolve().relative_to(project.resolve()).as_posix()
    except ValueError:
        return str(sdk)
    if relative == ".":
        return str(sdk)
    return relative


def agents_body(
    scan: Scan,
    state: str,
    host: str,
    customer: dict | None,
    skill_paths: list[str] | list[tuple[str, str]] | None = None,
    ide_paths: list[str] | None = None,
) -> str:
    """English AGENTS body. Skill lines are this product's When: only."""
    hit = scan.sdks[0]
    rows = [
        f"- Chip: {hit.family}  SDK: {hit.version}  release_id: {hit.release_id}",
        f"- State: {state}",
    ]
    if state == "sdk_celestia":
        rows[1] += f"  Product: {scan.product or ''}  Form: {scan.form or ''}"
        rows.extend(
            [
                "- Reply in the user's latest language only (Han/CJK → Chinese, else English). No translation. No echo of these rules.",
                "- Chip, SDK, release_id, product, and form above are known. Do not ask them.",
                "- A `CONFIG_*=n` or absent key in this product's config.mk is off. Do not plan it or ask about it.",
                "- Match one `when` and open only that skill. Do not ask which skill. Do not read the others.",
                "- Ask UI only for a value missing from this file, devstudio.yaml, and that skill. One question, then continue.",
                "- Plan before edits. Write only via apply. NEED_* → Ask UI (AskQuestion / elicitation / options). No tkinter. No idle wait.",
                "- No Makefile / Kconfig / config.mk module switches.",
                "- regs / Sensor ID / VTS / fps / init seq: only via `devstudio-rules`.",
                "- search: only via `devstudio-knowledge`. No hit → `not indexed` and stop.",
                "- board IP: use if given; else Ask UI. Never invent, never silent-pick, never DEVSTUDIO_UI=desktop.",
                "- env: `devstudio doctor`. On fail, Ask UI, then `doctor --set-host ssh --ssh-host … --ssh-workdir …`.",
            ]
        )
    elif state == "sdk_customer_app" and customer:
        rows.extend(
            [
                f"- Write only HAL out: `{customer['hal_out']}`",
                f"- HAL interface: `{customer['hal_interface']}`",
                f"- Build: `{customer['command']}`  Host: {host}",
                "- Downstream calls must exist in current SDK headers",
            ]
        )
    else:
        rows.extend(
            [
                f"- Do not write the SDK tree; plans/logs/reports → `{data_root(scan.project)}`",
                "- Do not generate applications or HAL",
            ]
        )
    rows.extend(_reference_rows(skill_paths or [], ide_paths or []))
    return "# DevStudio AGENTS\n" + "\n".join(rows) + "\n"


# AGENTS.md keeps the English When:. 何时用 stays in the skill file.
_WHEN_MARKS = ("When:", "何时用：")
_HINT_LIMIT = 72
# Dropped from the index unless this product's config.mk enables a gate.
_HINT_GATES = (
    ("lvgl", ("CONFIG_THIRD_PARTY_LVGL", "CONFIG_FW_GUI_LVGL")),
    ("nimble", ("CONFIG_THIRD_PARTY_NIMBLE",)),
)
# Clause tokens kept in When: only when CONFIG_OS_NAME=aos (shared skills may mention AOS).
_AOS_HINT_MARKERS = (
    "aos",
    "xip",
    "rhino",
    "taskbt",
    "kdumpsys",
    "massboot",
    "config-impact",
    "stack-depth",
    "memory/xip",
)
_CJK_GAP = re.compile(r"(?<=[\u3000-\u9fff\uff00-\uffef]) (?=[\u3000-\u9fff\uff00-\uffef])")
_SKILL_SUFFIX = "/SKILL.md"
_SKILL_PREFIX = "devstudio/"


def skill_hint(
    path: Path,
    *,
    product: str = "",
    enabled: set[str] | None = None,
    os_name: str = "",
    release_id: str = "",
) -> str:
    """English When: for AGENTS.md, trimmed to this product/OS/SDK. 何时用 is the fallback."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    description = _frontmatter_description(text)
    if description:
        en = _mark_text(description, "When:")
        zh = _mark_text(description, "何时用：")
        chosen = en or zh or _first_sentence(description)
        return _clip(
            minimize_hint(
                chosen,
                product=product,
                enabled=enabled,
                os_name=os_name,
                release_id=release_id,
            )
        )
    return _clip(
        minimize_hint(
            _first_sentence(_first_paragraph(text)),
            product=product,
            enabled=enabled,
            os_name=os_name,
            release_id=release_id,
        )
    )


def minimize_hint(
    hint: str,
    *,
    product: str = "",
    enabled: set[str] | None = None,
    os_name: str = "",
    release_id: str = "",
) -> str:
    """Drop other product names, disabled libs, and OS/SDK-unsupported clauses."""
    del release_id  # reserved for future per-release hint gates
    flags = enabled or set()
    text = hint
    if "nova" not in product.lower():
        text = re.sub(r"\bNova\b", "", text)
    for token, gates in _HINT_GATES:
        if any(gate in flags for gate in gates):
            continue
        text = re.sub(
            rf"(?i)(?<![A-Za-z0-9_])(?:{re.escape(token)}/|/{re.escape(token)}(?![A-Za-z0-9_])|{re.escape(token)}(?![A-Za-z0-9_]))",
            "",
            text,
        )
    if (os_name or "").lower() != "aos":
        text = _drop_marked_clauses(text, _AOS_HINT_MARKERS)
    return _tidy_hint(text)


def _drop_marked_clauses(text: str, markers: tuple[str, ...]) -> str:
    """Drop comma/or-separated When: clauses that mention unsupported capability markers."""
    parts = re.split(r",\s*", text)
    kept: list[str] = []
    for part in parts:
        chunk = part.strip()
        if not chunk:
            continue
        # Leading "or …" after a prior comma split
        bare = re.sub(r"(?i)^or\s+", "", chunk)
        lower = bare.lower()
        if any(marker in lower for marker in markers):
            continue
        kept.append(chunk)
    return ", ".join(kept)


def _tidy_hint(text: str) -> str:
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,;:])", r"\1", text)
    return text.strip()


def _mark_text(description: str, mark: str) -> str:
    if mark not in description:
        return ""
    text = description.split(mark, 1)[1]
    for other in _WHEN_MARKS:
        if other != mark and other in text:
            text = text.split(other, 1)[0]
    return text.strip()


def skill_ref(path: str) -> str:
    """Short AGENTS skill id: celestia/.../name (open as devstudio/<id>/SKILL.md)."""
    ref = path.replace("\\", "/")
    if ref.endswith(_SKILL_SUFFIX):
        ref = ref[: -len(_SKILL_SUFFIX)]
    marker = "/" + _SKILL_PREFIX  # "/devstudio/"
    idx = ref.rfind(marker)
    if idx >= 0:
        return ref[idx + len(marker) :]
    if ref.startswith(_SKILL_PREFIX):
        return ref[len(_SKILL_PREFIX) :]
    return ref


def _frontmatter_description(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    parts: list[str] = []
    inside = False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            inside = True
            value = line[len("description:"):].strip()
            if value and value not in (">", ">-", "|", "|-"):
                parts.append(value)
            continue
        if inside:
            if line[:1] in (" ", "\t"):
                parts.append(line.strip())
            else:
                inside = False
    return _CJK_GAP.sub("", " ".join(part for part in parts if part)).strip()


def _first_paragraph(text: str) -> str:
    paragraph: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or (not stripped and not paragraph):
            continue
        if not stripped:
            break
        paragraph.append(stripped)
    return " ".join(paragraph)


def _first_sentence(text: str) -> str:
    end = text.find("。")
    return text[: end + 1] if end >= 0 else text


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) <= _HINT_LIMIT:
        return text
    cut = text[:_HINT_LIMIT]
    for sep in ("、", "，", ",", "；", ";", "。", ".", " "):
        idx = cut.rfind(sep)
        if idx >= _HINT_LIMIT // 2:
            return cut[:idx].rstrip("、，,；; ") + "…"
    return text[: _HINT_LIMIT - 1] + "…"


def _reference_rows(skill_paths: list[str] | list[tuple[str, str]], ide_paths: list[str]) -> list[str]:
    rows = [
        "- Skills (`id | when`): open that file before its tools; never copy into `.cursor` / `.claude` / `.vscode`:",
    ]
    for item in skill_paths:
        path, hint = item if isinstance(item, tuple) else (item, "")
        ref = skill_ref(path)
        rows.append(f"  - {ref}" + (f" | {hint}" if hint else ""))
    if ide_paths:
        rows.append("- MCP (IDE loads from `devstudio/ide/`; else run `devstudio` CLI):")
        rows.extend(f"  - {path}" for path in ide_paths)
    return rows


def project_yaml(scan: Scan, state: str, host: str, customer: dict | None) -> dict:
    hit = scan.sdks[0]
    command = _build_command(scan, state, customer)
    data = {
        "state": state,
        "release_id": hit.release_id,
        "sdk": {"root": _display_sdk(scan.project, hit.path)},
        "build": {"command": command, "host": host},
    }
    if scan.product:
        data["project"] = {"name": scan.product}
    data["target"] = {"chip": chip_of(hit.family)}
    if state == "sdk_only":
        data["write"] = {"model": "workspace"}
    else:
        data["write"] = {"model": "in_tree"}
    if customer:
        if "app_root" in customer:
            data["customer"] = {
                "app_root": customer["app_root"],
                "hal_interface": customer.get("hal_interface", ""),
                "hal_out": customer.get("hal_out", ""),
            }
        if host == "ssh" or str(host).startswith("ssh"):
            data["build"]["ssh_host"] = customer.get("ssh_host", "")
            data["build"]["ssh_workdir"] = customer.get("ssh_workdir", "")
    data["device"] = {"channel": "studio_frame" if state == "sdk_celestia" else "none"}
    data["data"] = {"root": str(data_root(scan.project))}
    return data


def _build_command(scan: Scan, state: str, customer: dict | None) -> str:
    hit = scan.sdks[0]
    if state == "sdk_celestia":
        return f"./build.sh --product-name {scan.product or '<product>'}"
    if state == "sdk_customer_app" and customer:
        return customer["command"]
    if (hit.path / "Makefile").is_file():
        return "make"
    return "./auto_build.sh"
