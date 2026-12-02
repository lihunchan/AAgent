"""包装进程：python3 -m aagent.runner <运行目录>

存在的理由：让服务重启不影响正在跑的活。它由服务以新会话组启动，
把真正的 CLI 的输出直接写进文件，结束时把退出码写进 exit.json。
服务只是这些文件的读者。

这个文件只用标准库里最基础的东西，不导入 aagent 的其他模块。
"""
import json
import os
import signal
import subprocess
import sys
import time


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _start_time(pid):
    """进程启动时间，用来和进程号一起识别"是不是还是那个进程"。"""
    try:
        out = subprocess.check_output(["/bin/ps", "-o", "lstart=", "-p", str(pid)],
                                      stderr=subprocess.DEVNULL)
        return out.decode("utf-8", "replace").strip()
    except (subprocess.CalledProcessError, OSError):
        return ""


def main(argv):
    if len(argv) != 2:
        sys.stderr.write("用法：python3 -m aagent.runner <运行目录>\n")
        return 2
    run_dir = argv[1]
    # 自行脱离启动它的服务进程：中间进程立即退出，真正干活的进程交给系统收养。
    # 这样服务不用回收它，也不会因为服务退出而留下僵尸进程。
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    with open(os.path.join(run_dir, "launch.json"), "r", encoding="utf-8") as fh:
        launch = json.load(fh)

    stdin_path = os.path.join(run_dir, "prompt.txt")
    stdin = open(stdin_path, "rb") if os.path.exists(stdin_path) else open(os.devnull, "rb")
    out = open(os.path.join(run_dir, "stdout.log"), "ab", buffering=0)
    err = open(os.path.join(run_dir, "stderr.log"), "ab", buffering=0)

    try:
        child = subprocess.Popen(launch["argv"], cwd=launch.get("cwd") or None,
                                 env=launch.get("env") or None,
                                 stdin=stdin, stdout=out, stderr=err)
    except OSError as exc:
        err.write(("无法启动：%s\n" % exc).encode("utf-8"))
        _write_json(os.path.join(run_dir, "exit.json"),
                    {"code": 127, "signal": 0, "ended_at": time.time(), "error": str(exc)})
        return 127

    _write_json(os.path.join(run_dir, "pid.json"), {
        "wrapper_pid": os.getpid(),
        "wrapper_started": _start_time(os.getpid()),
        "child_pid": child.pid,
        "child_started": _start_time(child.pid),
        "pgid": os.getpgid(0),
    })

    # 用捕获函数转发信号。不能设成忽略：被忽略的信号会被子进程继承，CLI 就收不到中断了。
    def forward(signum, _frame):
        try:
            child.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGTERM, forward)

    code = child.wait()
    data = {"code": code if code >= 0 else 128 - code, "signal": -code if code < 0 else 0,
            "ended_at": time.time()}
    _write_json(os.path.join(run_dir, "exit.json"), data)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
