"""结构化产物：schema 加载、极简校验器、代码层面的规则。

schema 文件在仓库的 schemas/ 目录，只用三家执行端都支持的子集：
对象、数组、枚举、required、additionalProperties:false。
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .config import REPO_ROOT

MODES = ("propose", "consult", "build", "review", "verify")

MODE_LABEL = {
    "propose": "独立出方案",
    "consult": "顾问",
    "build": "执行",
    "review": "审查",
    "verify": "核查",
    "host": "宿主",
}

WRITE_MODES = ("build",)

RECEIPT_OF = {
    "build": "receipt_build",
    "propose": "proposal",
    "consult": "advice",
    "review": "review",
    "verify": "verification",
}

ORDER_OF = {
    "build": "order_build",
    "propose": "order_propose",
    "consult": "order_consult",
    "verify": "order_verify",
}

# 每种要交给内核的 JSON 长什么样。报错时原样给出来，写的人照着改一次就能过。
SHAPE = {
    "spec": '{"goal": "一句话说清要做成什么", "acceptance": ["验收标准，每条都能判断是否达到"], '
            '"not_doing": ["这次明确不做的事"], "constraints": []}',
    "plan": '{"goal": "…", "not_doing": ["…"], "assumptions": [], '
            '"steps": [{"who": "总调度", "mode": "自己做", "what": "…"}, {"who": "后端工程师", "mode": "执行", "what": "…"}], '
            '"validation": "怎么用最小的代价验证方向", "risks": [], '
            '"merged": {"agreed": [], "adopted": [], "rejected": [], "undecided": []}}',
    "order_build": '{"goal": "…", "background": "", "interface": "已经定死的接口", "acceptance": ["…"], '
                   '"owned_paths": ["src/api/**"], "also_change": [], "not_to_do": [], "attachments": []}',
    "order_propose": '{"background": "只写事实，不写你的方案和倾向", "attachments": []}',
    "order_consult": '{"draft": "要请人改的草稿", "audience": "给谁用的", "goal": "要让人做成什么", "attachments": []}',
    "order_verify": '{"claims": ["待核对的说法"], "background": "", "attachments": []}',
    "return": '{"reasons": ["具体到文件和现象的意见"]}',
}
SHAPE_NAME = {"spec": "需求卡", "plan": "方案卡", "order_build": "派活单", "order_propose": "派活单",
              "order_consult": "派活单", "order_verify": "派活单", "return": "退回意见"}


def shape_hint(kind: str) -> str:
    if kind not in SHAPE:
        return ""
    return "%s要写成 JSON，像这样：%s" % (SHAPE_NAME[kind], SHAPE[kind])


_cache: Dict[str, Dict[str, Any]] = {}


def load(name: str) -> Dict[str, Any]:
    if name not in _cache:
        path = REPO_ROOT / "schemas" / (name + ".json")
        _cache[name] = json.loads(path.read_text(encoding="utf-8"))
    return _cache[name]


def for_vendor(name: str, vendor: str = "") -> Dict[str, Any]:
    """给执行端用的 schema。去掉 title 这个注解关键字（部分实现不认），其余保持交集子集。

    注意区分两种 title：schema 节点上的 title 是注解，要去掉；
    properties 里名叫 title 的是字段（审查发现的标题），必须留着，否则 required 会指向不存在的字段。
    """

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            out: Dict[str, Any] = {}
            for key, value in node.items():
                if key == "title" and isinstance(value, str):
                    continue
                if key == "properties" and isinstance(value, dict):
                    out[key] = {prop: strip(sub) for prop, sub in value.items()}
                else:
                    out[key] = strip(value)
            return out
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    return strip(load(name))


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def validate(schema: Dict[str, Any], value: Any, path: str = "") -> List[str]:
    """返回错误列表（空列表表示通过）。每条错误指明字段路径和原因。"""
    errors: List[str] = []
    where = path or "根"
    types = schema.get("type")
    if types is not None:
        allowed = types if isinstance(types, list) else [types]
        if not any(_TYPE_CHECKS.get(t, lambda _v: False)(value) for t in allowed):
            errors.append("%s：类型应为 %s" % (where, "/".join(allowed)))
            return errors
    if "enum" in schema and value not in schema["enum"]:
        errors.append("%s：取值应为 %s 之一" % (where, "、".join(str(x) for x in schema["enum"])))
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append("%s：缺少字段 %s" % (where, key))
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append("%s：多了字段 %s" % (where, key))
        for key, sub in props.items():
            if key in value:
                errors.extend(validate(sub, value[key], (path + "." + key) if path else key))
    elif isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                errors.extend(validate(items, item, "%s[%d]" % (path, index)))
    return errors


def parse_json_text(text: str) -> Optional[Any]:
    """从模型输出里取 JSON。容忍代码围栏和前后多余的文字。"""
    if not text:
        return None
    raw = text.strip()
    fence = re.match(r"^```[a-zA-Z]*\s*\n(.*)\n```\s*$", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except ValueError:
            return None
    return None


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def check_order(mode: str, order: Any) -> List[str]:
    """派活单校验：schema 之外再加跨字段规则。报错要写清怎么改。"""
    name = ORDER_OF.get(mode)
    if not name:
        return ["协作方式 %s 不需要派活单" % MODE_LABEL.get(mode, mode)]
    errors = validate(load(name), order)
    if errors:
        return errors
    if mode == "build":
        if _blank(order["goal"]):
            errors.append("goal 不能为空：写清要做成什么")
        if not [a for a in order["acceptance"] if not _blank(a)]:
            errors.append("acceptance 至少一条：写出能判断是否达到的验收标准")
        if not [p for p in order["owned_paths"] if not _blank(p)]:
            errors.append("owned_paths 至少一条：写出允许改动的路径，例如 src/api/**")
        for item in order["owned_paths"]:
            if item.startswith("/") or ".." in item.split("/"):
                errors.append("owned_paths 里的 %s 不合法：要用相对工作树根目录的路径" % item)
    elif mode == "consult":
        if _blank(order["draft"]):
            errors.append("draft 不能为空：把要请对方看的草稿原文放进来")
        if _blank(order["audience"]) or _blank(order["goal"]):
            errors.append("audience 和 goal 都要写：这是给谁用的、要让人做成什么")
    elif mode == "verify":
        if not [c for c in order["claims"] if not _blank(c)]:
            errors.append("claims 至少一条：写出待核对的说法")
    return errors


def check_spec(spec: Any) -> List[str]:
    errors = validate(load("spec"), spec)
    if errors:
        return errors
    if _blank(spec["goal"]):
        errors.append("goal 不能为空")
    if not [a for a in spec["acceptance"] if not _blank(a)]:
        errors.append("acceptance 至少一条：没有验收标准就没法判断做没做完")
    return errors


def check_plan(plan: Any) -> List[str]:
    errors = validate(load("plan"), plan)
    if errors:
        return errors
    if _blank(plan["goal"]):
        errors.append("goal 不能为空")
    if not [a for a in plan["not_doing"] if not _blank(a)]:
        errors.append("not_doing 至少一条：写出这次明确不做的事")
    if not plan["steps"]:
        errors.append("steps 至少一条：写出谁做什么")
    if _blank(plan["validation"]):
        errors.append("validation 不能为空：写出怎么用最小的代价验证方向")
    return errors


def receipt_problems(mode: str, receipt: Any) -> List[str]:
    """回执校验。返回的每一条都会原样反馈给执行者。"""
    if receipt is None:
        return ["没有交回结构化结果"]
    errors = validate(load(RECEIPT_OF[mode]), receipt)
    if errors:
        return errors
    if mode == "build":
        if _blank(receipt["summary"]):
            errors.append("summary 是空的：用三句话说清做了什么")
    elif mode == "propose":
        if _blank(receipt["summary"]) or not receipt["steps"]:
            errors.append("方案是空的：summary 和 steps 都要有内容")
    elif mode == "consult":
        if _blank(receipt["overall"]):
            errors.append("overall 是空的：给出总体判断")
    elif mode == "review":
        if _blank(receipt["scope_checked"]):
            errors.append("scope_checked 是空的：写清实际看了哪些文件和提交")
        if receipt["verdict"] == "pass" and receipt["blockers"]:
            errors.append("verdict 是 pass 但列了 blockers：二者矛盾，请改其中之一")
    elif mode == "verify":
        if not receipt["claims"]:
            errors.append("claims 是空的：逐条给出核对结果")
    return errors


MIN_TRIGGER_CHARS = 12


def normalize_review(review: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    """没写清触发路径的"拦上线"自动降为建议。返回（规范化后的审查意见，降级条数）。

    这是治"连退三轮、后两轮全是第一轮的延伸"的关键：拦上线必须说得出怎么发生。
    """
    kept: List[Dict[str, Any]] = []
    suggestions = list(review.get("suggestions") or [])
    downgraded = 0
    for item in review.get("blockers") or []:
        how = (item.get("how_it_happens") or "").strip()
        if len(how) < MIN_TRIGGER_CHARS:
            downgraded += 1
            suggestions.append({
                "title": item.get("title") or "",
                "where": item.get("where") or "",
                "note": "（原为拦上线，因未写清触发路径被降为建议）" + (item.get("fix_hint") or ""),
            })
        else:
            kept.append(item)
    out = dict(review)
    out["blockers"] = kept
    out["suggestions"] = suggestions
    out["verdict"] = "block" if kept else "pass"
    return out, downgraded
