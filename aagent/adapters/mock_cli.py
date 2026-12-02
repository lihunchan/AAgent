"""模拟 CLI：python3 -m aagent.adapters.mock_cli …

两种用法：
1. 测试用剧本（环境变量 AAG_MOCK_PLAYBOOK 指向一个 JSON 文件）：按规则匹配，逐步执行。
2. 没有剧本时走默认行为：各种协作方式给出像样的假结果；当总调度时按回合消息里的
   标记（[人]、[回执 …]、[拍板 …]、[审查 …]）推进一条完整的演示链路。

输出是一行一个 JSON：start、text、tool、notice、result。
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time

PYTHON = "/usr/bin/python3"


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def result(ok=True, text="", structured=None, failure="", error="", denials=None, reset_at=0,
           tokens=1200):
    out({"t": "result", "ok": ok, "text": text, "structured": structured, "failure": failure,
         "error": error, "denials": denials or [], "reset_at": reset_at,
         "usage": {"input": tokens, "cached": int(tokens * 0.6), "output": int(tokens * 0.2),
                   "cost_usd": 0.0},
         "context": {"used": tokens * 3, "window": 1000000}})


class Ctx:
    def __init__(self, args, system, prompt):
        self.args = args
        self.system = system
        self.prompt = prompt
        self.delay = float(os.environ.get("AAG_MOCK_DELAY", "0.15"))
        self.scratch = os.environ.get("AAG_DIR", "")
        self.last = {}

    def pause(self, factor=1.0):
        if self.delay > 0:
            time.sleep(self.delay * factor)

    def fill(self, value):
        if isinstance(value, str):
            return (value.replace("{dispatch}", self.args.dispatch).replace("{task}", self.args.task)
                    .replace("{scratch}", self.scratch).replace("{run}", self.args.run))
        if isinstance(value, list):
            return [self.fill(v) for v in value]
        if isinstance(value, dict):
            return {k: self.fill(v) for k, v in value.items()}
        return value

    def aag(self, argv):
        """像真正的总调度那样通过 Bash 调 aag。"""
        cmd = [PYTHON, "-B", "-m", "aagent.cli"] + [str(a) for a in argv]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, timeout=150)
            raw = (proc.stdout or "").strip().splitlines()
            data = json.loads(raw[-1]) if raw else {}
        except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
            data = {"ok": False, "message": "aag 调用失败：%s" % exc}
        self.last = data
        out({"t": "tool", "name": "aag " + " ".join(str(a) for a in argv[:2]),
             "detail": str(data.get("message") or "")[:200]})
        return data

    def scratch_file(self, name, content):
        path = os.path.join(self.scratch, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(content, str):
                fh.write(content)
            else:
                json.dump(content, fh, ensure_ascii=False, indent=1)
        return path

    def write(self, rel, content, append=False):
        path = os.path.join(os.getcwd(), rel)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a" if append else "w", encoding="utf-8") as fh:
            fh.write(content)
        out({"t": "tool", "name": "edit", "detail": rel})


# ---------------------------------------------------------------- 剧本

def load_playbook():
    path = os.environ.get("AAG_MOCK_PLAYBOOK")
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def bump(key):
    """给一个键计数并返回新值。"""
    # 每个键一个计数文件，加文件锁：总调度和职位的模拟进程会同时运行，
    # 共用一个文件读改写会互相覆盖。
    import fcntl
    import hashlib
    home = os.environ.get("AAG_MOCK_HOME") or "."
    folder = os.path.join(home, "mock_state")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, hashlib.sha1(key.encode("utf-8")).hexdigest()[:16])
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        raw = fh.read().strip()
        count = (int(raw) if raw.isdigit() else 0) + 1
        fh.seek(0)
        fh.truncate()
        fh.write(str(count))
        fh.flush()
    return count


def attempt_number(args):
    """同一个派活（或同一个任务的总调度）第几次被叫起来。"""
    return bump("%s|%s|%s" % (args.dispatch or args.task, args.kind, args.mode))


def pick_steps(playbook, args, prompt, attempt):
    for index, rule in enumerate(playbook.get("rules", [])):
        match = rule.get("match", {})
        if "kind" in match and match["kind"] != args.kind:
            continue
        if "mode" in match and match["mode"] != args.mode:
            continue
        if "role" in match and match["role"] != args.role:
            continue
        if "attempt" in match and int(match["attempt"]) != attempt:
            continue
        if "contains" in match and match["contains"] not in prompt:
            continue
        # nth：其余条件都符合的运行里，只有第 n 次命中这条规则。用来演"第一次失败、重派就好了"。
        if "nth" in match and bump("rule-%d" % index) != int(match["nth"]):
            continue
        return rule.get("steps", [])
    return None


def run_steps(ctx, steps):
    for step in steps:
        if "sleep" in step:
            time.sleep(float(step["sleep"]))
        elif "text" in step:
            out({"t": "text", "text": ctx.fill(step["text"])})
        elif "tool" in step:
            out({"t": "tool", "name": step["tool"].get("name", ""), "detail": step["tool"].get("detail", "")})
        elif "write" in step:
            for rel, content in step["write"].items():
                ctx.write(ctx.fill(rel), ctx.fill(content))
        elif "append" in step:
            for rel, content in step["append"].items():
                ctx.write(ctx.fill(rel), ctx.fill(content), append=True)
        elif "delete" in step:
            try:
                os.remove(os.path.join(os.getcwd(), ctx.fill(step["delete"])))
            except OSError:
                pass
        elif "scratch" in step:
            for name, content in step["scratch"].items():
                ctx.scratch_file(ctx.fill(name), ctx.fill(content))
        elif "aag" in step:
            ctx.aag(ctx.fill(step["aag"]))
        elif "garbage" in step:
            sys.stdout.write(step["garbage"] + "\n")
            sys.stdout.flush()
        elif "ignore_sigint" in step:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        elif "hang" in step:
            while True:
                time.sleep(1)
        elif "crash" in step:
            sys.stdout.flush()
            os._exit(int(step["crash"]))
        elif "empty" in step:
            result(ok=True, text="", structured=None)
            return
        elif "fail" in step:
            reset = time.time() + float(step.get("reset_in", 0)) if step.get("reset_in") else 0
            result(ok=False, failure=step["fail"], error=step.get("error", "模拟失败"), reset_at=reset)
            return
        elif "result" in step:
            spec = ctx.fill(step["result"])
            result(ok=spec.get("ok", True), text=spec.get("text", ""), structured=spec.get("structured"),
                   failure=spec.get("failure", ""), error=spec.get("error", ""),
                   denials=spec.get("denials"))
            return
        elif "default" in step:
            default_behavior(ctx)
            return
    # 剧本走完却没有给结果：当作没交回内容
    result(ok=True, text="", structured=None)


# ---------------------------------------------------------------- 默认行为

def section(prompt, title):
    """取 '# 标题' 到下一个 '# ' 之间的内容。"""
    match = re.search(r"^# %s[^\n]*\n(.*?)(?=^# |\Z)" % re.escape(title), prompt, re.S | re.M)
    return match.group(1).strip() if match else ""


def bullets_after(text, label):
    match = re.search(re.escape(label) + r"[^\n]*\n((?:- [^\n]*\n?)+)", text)
    if not match:
        return []
    return [line[2:].strip() for line in match.group(1).splitlines() if line.startswith("- ")]


def owned_target(path, dispatch):
    tag = (dispatch or "d").replace(".", "-").replace("/", "-")
    if path.endswith("/**"):
        return path[:-3] + "/aag_%s.txt" % tag
    if path == "**":
        return "aag_%s.txt" % tag
    if "*" in path:
        return path.replace("**/", "").replace("*", "aag_" + tag)
    return path


def default_build(ctx):
    order = section(ctx.prompt, "派活单")
    goal = re.search(r"目标：(.*)", order)
    owned = bullets_after(order, "可写范围")
    targets = [owned_target(p, ctx.args.dispatch) for p in owned[:1]] or ["aag_output.txt"]
    ctx.pause(2)
    out({"t": "text", "text": "读完派活单，开始实现。"})
    for rel in targets:
        ctx.write(rel, "由 %s 完成：%s\n" % (ctx.args.role or "执行者", goal.group(1).strip() if goal else ""),
                  append=os.path.exists(rel))
    ctx.pause(2)
    result(structured={
        "status": "done",
        "summary": "（模拟）按派活单完成了实现，改动集中在可写范围内。",
        "changed_files": targets,
        "tests_run": [],
        "verified": ["改动文件都在可写范围内"],
        "open_questions": [],
        "risks": [],
        "handoff": "",
    })


def default_propose(ctx):
    ctx.pause(2)
    result(structured={
        "summary": "（模拟）建议先做最小的一步，把能直接感知的部分做顺，再决定要不要扩大范围。",
        "approach": "先挑一个使用最频繁的入口做透，用它验证方向，其余入口等验证后再跟进。",
        "steps": ["确认最常用的入口", "只改这一处并让人实际用一遍", "根据反馈决定是否推广到其余入口"],
        "not_doing": ["不重写整体结构", "不引入新的依赖"],
        "assumptions": ["现有结构允许只改一处而不牵连其他地方"],
        "risks": ["只改一处可能导致各入口体验不一致"],
        "speculations": ["我没有看到线上数据，'最常用的入口'是推测"],
        "cheapest_validation": "做出这一处之后请两位使用者各用五分钟，看他们是否注意到变化。",
    })


def default_consult(ctx):
    ctx.pause(2)
    result(structured={
        "overall": "（模拟）整体能看懂，但解释性的字偏多，状态用语不够统一。",
        "changes": [{"where": "第一句", "current": "选中对话里的一段话，点侧边问，就能在这儿顺便问一句",
                     "suggested": "选中一段话，在旁边问一句", "why": "空状态只需要告诉人下一步做什么"}],
        "keep": ["按钮上的动词已经很清楚"],
        "speculations": ["我没有看到实际功能，'不打断正在做的事'是否成立需要核实"],
    })


def default_verify(ctx):
    claims = bullets_after(ctx.prompt, "# 待核对的说法") or ["（没有给出说法）"]
    ctx.pause(2)
    result(structured={
        "summary": "（模拟）逐条核对完毕。",
        "claims": [{"claim": c, "status": "unsure", "evidence": "模拟执行端没有查证能力，标为存疑"}
                   for c in claims],
    })


def default_review(ctx):
    patch_path = re.search(r"补丁文件：(\S+?)（", ctx.prompt)
    patch = ctx.prompt
    if patch_path and os.path.exists(patch_path.group(1)):
        with open(patch_path.group(1), "r", encoding="utf-8", errors="replace") as fh:
            patch += fh.read()
    round_no = re.search(r"第 (\d+) 轮审查", ctx.prompt)
    always = "AAG-BLOCK-ALWAYS" in patch
    first = "AAG-BLOCK" in patch and (not round_no or round_no.group(1) == "1")
    ctx.pause(2)
    if always or first:
        result(structured={
            "verdict": "block",
            "blockers": [{
                "title": "留有会在上线后触发的占位标记",
                "how_it_happens": "任何用户打开这个页面时都会读到带 AAG-BLOCK 标记的那一行，页面会把它当成正文显示出来。",
                "where": "补丁中带 AAG-BLOCK 的行",
                "fix_hint": "删掉这行占位内容",
            }],
            "suggestions": [{"title": "命名可以更具体", "where": "新增文件", "note": "不影响合并"}],
            "scope_checked": "读了补丁里的全部改动。",
        })
    else:
        result(structured={
            "verdict": "pass",
            "blockers": [],
            "suggestions": [{"title": "可以补一条说明", "where": "新增文件", "note": "不影响合并"}],
            "scope_checked": "读了补丁里的全部改动。",
        })


def default_host(ctx):
    prompt = ctx.prompt
    items = section_block(prompt, "【本回合要处理】")
    writable = "【本回合】可写" in prompt
    task = ctx.args.task
    human = [m.group(1).strip() for m in re.finditer(r"^\[人\] (.*)$", items, re.M)]
    receipts = re.findall(r"^\[回执 (D-\d+) (\S+) (\S+) (\S+)\]", items, re.M)
    ctx.pause(1)

    if "[审查 通过]" in items:
        result(text="审查通过了，没有拦上线的问题。合并卡已经在你的待拍板里，点一下就合进主干。")
        return

    if "[审查 未通过" in items:
        out({"t": "text", "text": "按审查意见修掉拦上线的问题。"})
        fixed = strip_marker()
        ctx.aag(["submit"])
        result(text="审查提的问题我修掉了（清理了 %d 处占位内容），已经重新送审。" % fixed)
        return

    if "[拍板 通过]" in items or ("[系统] 已登记为小活" in items and writable):
        do_work(ctx, task)
        return

    if "[送审未过]" in items:
        if "没有任何改动" in items and writable:
            do_work(ctx, task)
        else:
            result(text="送审没有通过，原因我看到了，这一步需要你来定怎么处理。")
        return

    receipts = [r for r in receipts if r[2] == "build"]
    if receipts:
        accepted = []
        for did, role, mode, outcome in receipts:
            ctx.aag(["show", did])
            if outcome == "通过":
                data = ctx.aag(["accept", did])
                if data.get("ok"):
                    accepted.append("%s（%s）" % (did, role))
        status = ctx.aag(["status"])
        inflight = (status.get("data") or {}).get("inflight", 0)
        if writable and inflight == 0 and (status.get("data") or {}).get("state") == "working":
            ctx.aag(["submit"])
            result(text="交回来的活我验过了，已采纳 %s。全部做完，已经送审。" % ("、".join(accepted) or "相关改动"))
        else:
            result(text="收到回执，已处理 %s。" % ("、".join(accepted) or "相关结果"))
        return

    if "[拍板 退回]" in items:
        note = re.search(r"\[拍板 退回\] (.*)", items)
        goal = (((ctx.aag(["status"]).get("data") or {}).get("spec") or {}).get("goal")) or ""
        plan = make_plan(ctx, "%s（按意见调整：%s）" % (goal[:90], note.group(1).strip() if note else ""), [])
        path = ctx.scratch_file("plan.json", plan)
        ctx.aag(["plan", "propose", "--file", path])
        result(text="方案按你的意见改过了，再看一眼。")
        return

    if human:
        text = human[-1]
        status = ctx.aag(["status"])
        state = (status.get("data") or {}).get("state", "")
        if state != "triage":
            if writable:
                ctx.write("demo/%s-notes.md" % task, "- 追加要求：%s\n" % text, append=True)
                result(text="收到，这条要求我记下并处理了。")
            else:
                result(text="收到。现在还在等拍板，拍板之后我一起处理。")
            return
        spec = {"goal": text[:120], "acceptance": ["改动能在界面或文件里直接看到", "不影响现有功能"],
                "not_doing": ["不顺手加别的功能"], "constraints": []}
        ctx.aag(["spec", "set", "--file", ctx.scratch_file("spec.json", spec)])
        big = "@" in text or len(text) > 60 or any(k in text for k in ("方案", "架构", "后端", "重构"))
        if not big:
            ctx.aag(["triage", "small", "--reason", "改动很小，集中在一处，自己做比派出去快"])
            result(text="这是个小活，我直接做，做完送审。")
            return
        ctx.aag(["triage", "big", "--reason", "涉及多处联动，需要别的职位参与，先出方案"])
        second = []
        if "军师" in prompt:
            order = {"background": "现状：项目里还没有对应的实现。约束：不引入新依赖。", "attachments": []}
            data = ctx.aag(["dispatch", "军师", "--mode", "propose",
                            "--file", ctx.scratch_file("order-propose.json", order), "--wait", "60"])
            receipt = (data.get("data") or {}).get("receipt") or {}
            second = receipt.get("steps") or []
        plan = make_plan(ctx, text, second)
        ctx.aag(["plan", "propose", "--file", ctx.scratch_file("plan.json", plan)])
        result(text="方案出好了。我自己出了一份，也请军师独立出了一份，合并后的方案卡在你的待拍板里。")
        return

    result(text="收到。")


def section_block(prompt, marker):
    index = prompt.find(marker)
    return prompt[index + len(marker):] if index >= 0 else prompt


def make_plan(ctx, text, second_steps):
    steps = [{"who": "总调度", "mode": "自己做", "what": "完成页面和说明文字的改动"}]
    if "后端" in text:
        steps.append({"who": "后端工程师", "mode": "执行", "what": "实现服务端部分，接口见派活单"})
    steps.append({"who": "审查员", "mode": "审查", "what": "合并前把关"})
    return {
        "goal": text[:120],
        "not_doing": ["不改动与这次需求无关的模块", "不引入新的依赖"],
        "assumptions": ["现有结构允许分开改前后端"],
        "steps": steps,
        "validation": "先做出最常用的那一处，实际用一遍再决定是否铺开。",
        "risks": ["前后端分头做，接口理解可能不一致，所以接口写死在派活单里"],
        "merged": {
            "agreed": ["先做最小的一步"] if second_steps else [],
            "adopted": [second_steps[1]] if len(second_steps) > 1 else [],
            "rejected": [{"item": second_steps[2], "why": "这一步依赖线上数据，目前拿不到"}]
            if len(second_steps) > 2 else [],
            "undecided": [],
        },
    }


def do_work(ctx, task):
    status = ctx.aag(["status"])
    data = status.get("data") or {}
    goal = ((data.get("spec") or {}).get("goal")) or ""
    marker = ""
    if "一直拦" in goal:
        marker = "AAG-BLOCK-ALWAYS\n"
    elif "留个问题" in goal:
        marker = "AAG-BLOCK\n"
    out({"t": "text", "text": "开始动手。"})
    ctx.pause(2)
    ctx.write("demo/%s-frontend.md" % task, "# %s\n\n总调度完成的改动。\n%s" % (goal, marker))
    steps = ((data.get("plan") or {}).get("steps")) or []
    backend = [s for s in steps if s.get("who") == "后端工程师"]
    if backend and data.get("dispatches_total", 0) < 6:
        order = {
            "goal": backend[0].get("what") or "实现服务端部分",
            "background": "页面部分由总调度完成，放在 demo/ 目录。",
            "interface": "在 server/ 目录下新增实现文件，不改动别处。",
            "acceptance": ["server/ 下有对应的实现文件", "不改动 server/ 之外的文件"],
            "owned_paths": ["server/**"],
            "also_change": [],
            "not_to_do": ["不要改 demo/ 目录"],
            "attachments": [],
        }
        ctx.aag(["dispatch", "后端工程师", "--mode", "build",
                 "--file", ctx.scratch_file("order-build.json", order)])
        result(text="页面部分我改好了。服务端那块已经派给后端工程师，回执到了我来验收。")
        return
    ctx.aag(["submit"])
    result(text="改好了，已经送审。")


def strip_marker():
    count = 0
    for root, _dirs, files in os.walk(os.getcwd()):
        if ".git" in root.split(os.sep):
            continue
        for name in files:
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
            if "AAG-BLOCK\n" in text and "AAG-BLOCK-ALWAYS" not in text:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text.replace("AAG-BLOCK\n", ""))
                count += 1
    return count


def default_behavior(ctx):
    out({"t": "text", "text": "（模拟执行端）开始处理。"})
    if ctx.args.kind == "host":
        default_host(ctx)
    elif ctx.args.mode == "build":
        default_build(ctx)
    elif ctx.args.mode == "propose":
        default_propose(ctx)
    elif ctx.args.mode == "consult":
        default_consult(ctx)
    elif ctx.args.mode == "review":
        default_review(ctx)
    elif ctx.args.mode == "verify":
        default_verify(ctx)
    else:
        result(text="（模拟）完成。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--kind", default="dispatch")
    parser.add_argument("--mode", default="")
    parser.add_argument("--access", default="readonly")
    parser.add_argument("--role", default="")
    parser.add_argument("--run", default="")
    parser.add_argument("--task", default="")
    parser.add_argument("--dispatch", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--schema", default="")
    args = parser.parse_args()

    raw = sys.stdin.read()
    system, _, prompt = raw.partition("\n=====MOCK-SPLIT=====\n")
    ctx = Ctx(args, system, prompt)
    out({"t": "start", "session": args.session or ("mock-" + args.run)})

    playbook = load_playbook()
    if playbook is not None:
        attempt = attempt_number(args)
        steps = pick_steps(playbook, args, raw, attempt)
        if steps is not None:
            run_steps(ctx, steps)
            return 0
    default_behavior(ctx)
    return 0


if __name__ == "__main__":
    sys.exit(main())
