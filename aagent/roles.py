"""职位卡：解析、加载、席位解析、@ 提及解析。

职位卡是 Markdown，开头几行元数据（key: value），正文按二级标题分段。
加载顺序：仓库默认卡 → ~/.aagent/roles/ → 项目内 .aagent/roles/，后者覆盖前者。

席位直接写在职位卡里，一个职位可以按优先顺序列几个：
    seats: codex gpt-6.2-astra high, claude opus high
每一项是“执行端 模型 思考档位”，档位可以不写（用执行端自己的默认值）。
"""
import hashlib
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .config import REPO_ROOT, VENDOR_LABELS
from .schemas import MODE_LABEL, MODES

SECTION_KEYS = ("职责", "不负责", "移交", "交回")
SEAT_VENDORS = ("claude", "codex", "gemini")


def parse_seats(text: str) -> List[Dict[str, str]]:
    """把“codex gpt-6.2-astra high, claude opus”拆成席位列表。"""
    seats = []
    for item in re.split(r"[,，]", text or ""):
        parts = item.split()
        if not parts:
            continue
        seats.append({"vendor": parts[0], "model": parts[1] if len(parts) > 1 else "",
                      "effort": parts[2] if len(parts) > 2 else "", "extra": " ".join(parts[3:])})
    return seats


def format_seats(seats: Iterable[Any]) -> str:
    """parse_seats 的反向。字段里带空白或逗号会改变拆分结果，直接拒绝。"""
    out = []
    for seat in seats:
        if isinstance(seat, str):
            out.append(seat.strip())
            continue
        if not isinstance(seat, dict):
            raise ValueError("每个席位要写执行端、模型和思考档位")
        fields = [str(seat.get(key) or "").strip() for key in ("vendor", "model", "effort")]
        if not fields[0] or not fields[1]:
            raise ValueError("每个席位都要选执行端、写模型")
        for value in fields:
            if re.search(r"[\s,，]", value):
                raise ValueError("席位里的“%s”不能带空格或逗号" % value)
        out.append(" ".join(v for v in fields if v))
    return ", ".join(v for v in out if v)


class Role:
    def __init__(self, meta: Dict[str, str], sections: Dict[str, str], source: str = ""):
        self.id = meta.get("id", "").strip()
        self.name = meta.get("name", self.id).strip()
        self.tagline = meta.get("tagline", "").strip()
        self.access = meta.get("access", "readonly").strip()
        self.host = meta.get("host", "false").strip().lower() == "true"
        self.enabled = meta.get("enabled", "true").strip().lower() != "false"
        self.color = meta.get("color", "#64748b").strip().strip('"').strip("'")
        # 头像图标的名字，界面按名字画（web/js/icons.js）。只是外观：写得不像名字就当没写，界面用名称的第一个字。
        icon = meta.get("icon", "").strip().strip('"').strip("'")
        self.icon = icon if re.match(r"^[a-z][a-z0-9-]{0,30}$", icon) else ""
        self.modes = [m.strip() for m in meta.get("modes", "").split(",") if m.strip()]
        self.default_mode = meta.get("default_mode", self.modes[0] if self.modes else "").strip()
        self.seats = parse_seats(meta.get("seats", ""))
        try:
            self.order = int(meta.get("order", "99"))
        except ValueError:
            self.order = 99
        self.sections = sections
        self.source = source

    def problems(self) -> List[str]:
        errors = []
        if not re.match(r"^[a-z][a-z0-9_-]{1,30}$", self.id):
            errors.append("id 只能用小写字母、数字、连字符，且以字母开头")
        if not self.name:
            errors.append("name 不能为空")
        if self.access not in ("readonly", "write"):
            errors.append("access 只能是 readonly 或 write")
        if not self.seats:
            errors.append("至少要有一个席位")
        for seat in self.seats:
            if "." in seat["vendor"] and not seat["model"]:
                errors.append("席位要写成“执行端 模型 思考档位”，比如 claude opus high，不再用 %s 这样的别名" % seat["vendor"])
            elif seat["vendor"] not in SEAT_VENDORS:
                errors.append("席位的执行端只能是 %s，不能是 %s" % ("、".join(SEAT_VENDORS), seat["vendor"]))
            elif not seat["model"]:
                errors.append("%s 的席位要写模型" % VENDOR_LABELS[seat["vendor"]])
            elif seat["extra"]:
                errors.append("席位按“执行端 模型 思考档位”写，多了“%s”" % seat["extra"])
        valid = set(MODES) | {"host"}
        for mode in self.modes:
            if mode not in valid:
                errors.append("modes 里的 %s 不是合法的协作方式" % mode)
        if not self.modes:
            errors.append("modes 不能为空")
        if self.access == "readonly" and "build" in self.modes:
            errors.append("只读职位不能有执行方式")
        if self.default_mode not in self.modes:
            errors.append("default_mode 必须是 modes 之一")
        return errors

    def card_text(self) -> str:
        """给模型看的职位卡：只有职责边界和交回格式，没有人设。"""
        lines = ["职位：%s" % self.name]
        for key in SECTION_KEYS:
            body = (self.sections.get(key) or "").strip()
            if body:
                lines.append("【%s】%s" % (key, body))
        return "\n".join(lines)

    def public(self) -> Dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "tagline": self.tagline, "access": self.access,
            "host": self.host, "enabled": self.enabled, "color": self.color, "icon": self.icon,
            "modes": self.modes, "default_mode": self.default_mode,
            "seats": [{k: seat[k] for k in ("vendor", "model", "effort")} for seat in self.seats],
            "order": self.order, "sections": self.sections, "source": self.source,
        }


def parse_card(text: str, source: str = "") -> Role:
    meta: Dict[str, str] = {}
    body = text
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if match:
        for line in match.group(1).splitlines():
            if ":" in line and not line.strip().startswith("#"):
                key, _, value = line.partition(":")
                meta[key.strip()] = value.strip()
        body = match.group(2)
    sections: Dict[str, str] = {}
    current: Optional[str] = None
    buf: List[str] = []
    for line in body.splitlines():
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current, buf = heading.group(1), []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return Role(meta, sections, source)


def render_card(data: Dict[str, Any]) -> str:
    """把界面提交的职位数据写回 Markdown。"""
    meta_keys = ["id", "name", "tagline", "order", "host", "enabled", "access", "modes",
                 "default_mode", "seats", "color", "icon"]
    lines = ["---"]
    for key in meta_keys:
        if key not in data:
            continue
        value = data[key]
        if key == "icon" and not str(value or "").strip():
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif key == "seats":
            value = format_seats(value if isinstance(value, (list, tuple)) else [str(value)])
        elif isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value)
        elif key == "color":
            value = '"%s"' % str(value).strip('"')
        text = str(value).replace("\n", " ").strip()
        lines.append("%s: %s" % (key, text))
    lines.append("---")
    sections = data.get("sections") or {}
    for key in SECTION_KEYS:
        lines.append("## %s" % key)
        lines.append(str(sections.get(key) or "").strip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _read_dir(folder: Path, into: Dict[str, Role], tag: str) -> None:
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.md")):
        try:
            role = parse_card(path.read_text(encoding="utf-8"), tag + ":" + path.name)
        except OSError:
            continue
        if role.id and not role.problems():
            into[role.id] = role


def load_roles(home: Path, project_path: Optional[str] = None) -> Dict[str, Role]:
    roles: Dict[str, Role] = {}
    _read_dir(REPO_ROOT / "roles", roles, "默认")
    _read_dir(Path(home) / "roles", roles, "自定义")
    if project_path:
        _read_dir(Path(project_path) / ".aagent" / "roles", roles, "项目")
    return dict(sorted(roles.items(), key=lambda kv: (kv[1].order, kv[0])))


def host_role(roles: Dict[str, Role]) -> Optional[Role]:
    for role in roles.values():
        if role.host and role.enabled:
            return role
    return None


def seats_of(role: Role, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """职位的席位，按优先顺序。演示模式下保留名义上的执行端（界面、提交标注、审查覆盖都按它算），
    实际经由模拟执行端运行。"""
    out = []
    for seat in role.seats:
        item: Dict[str, Any] = {k: seat[k] for k in ("vendor", "model", "effort")}
        if cfg.get("demo"):
            item["via"] = "mock"
        out.append(item)
    return out


def resolve_seat(role: Role, cfg: Dict[str, Any], exclude_vendors: Iterable[str] = (),
                 vendor_ok: Optional[Callable[[str], bool]] = None) -> Optional[Dict[str, Any]]:
    """按职位卡里的顺序找第一个可用席位。"""
    excluded = set(exclude_vendors)
    for seat in seats_of(role, cfg):
        vendor = seat["vendor"]
        if vendor in excluded:
            continue
        if vendor_ok is not None and not vendor_ok(vendor):
            continue
        return seat
    return None


def seat_label(seat: Optional[Dict[str, Any]]) -> str:
    if not seat:
        return "无可用席位"
    vendor = VENDOR_LABELS.get(seat.get("vendor", ""), seat.get("vendor", ""))
    return "%s · %s" % (seat.get("model", ""), vendor)


def roster_text(roles: Dict[str, Role], cfg: Dict[str, Any]) -> str:
    """给总调度看的花名册。"""
    lines = []
    for role in roles.values():
        if not role.enabled or role.host:
            continue
        seat = resolve_seat(role, cfg)
        modes = "、".join("%s(%s)" % (MODE_LABEL.get(m, m), m) for m in role.modes)
        access = "可写" if role.access == "write" else "只读"
        lines.append("- %s（%s，%s，%s）：%s。不负责：%s" % (
            role.name, access, seat_label(seat), modes, role.tagline,
            (role.sections.get("不负责") or "").replace("\n", " ")))
    return "\n".join(lines)


def roster_signature(roles: Dict[str, Role], cfg: Dict[str, Any]) -> str:
    return hashlib.sha256(roster_text(roles, cfg).encode("utf-8")).hexdigest()[:12]


def parse_mentions(text: str, roles: Dict[str, Role]) -> Dict[str, Any]:
    """找出消息里 @ 了谁。

    返回 mentions（按出现顺序去重的职位 id）、leading（消息是否以某个 @职位 开头）、
    rest（去掉开头那个 @职位 之后的正文）。
    直派的判定在内核里做：以 @职位 开头，且全文只提到这一个职位。
    """
    names: List[Any] = []
    for role in roles.values():
        if not role.enabled:
            continue
        names.append((role.name, role.id))
        names.append((role.id, role.id))
    names.sort(key=lambda pair: -len(pair[0]))
    found: List[Any] = []
    for name, rid in names:
        for match in re.finditer(re.escape("@" + name), text):
            found.append((match.start(), match.end(), rid))
    found.sort()
    spans: List[Any] = []
    for start, end, rid in found:
        if spans and start < spans[-1][1]:
            continue  # 被更长的名字覆盖
        spans.append((start, end, rid))
    mentions: List[str] = []
    for _, _, rid in spans:
        if rid not in mentions:
            mentions.append(rid)
    stripped = text.lstrip()
    offset = len(text) - len(stripped)
    leading, rest = None, text.strip()
    if spans and spans[0][0] == offset:
        leading = spans[0][2]
        rest = text[spans[0][1]:].lstrip(" ，,：:　").strip()
    return {"mentions": mentions, "leading": leading, "rest": rest}
