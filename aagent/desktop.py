"""macOS 应用入口。窗口和本地服务共享进程，命令行服务也可以单独运行。"""
import argparse
import sys
from contextlib import ExitStack
from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="A-Agent", description="打开 macOS 调度台")
    parser.add_argument("--demo", action="store_true", help="使用演示数据和模拟执行端")
    parser.add_argument("--home", help="指定本地数据目录")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print("桌面窗口需要 macOS。", file=sys.stderr)
        return 1
    from .mac_window import setup_window, show_error

    service = ExitStack()
    try:
        from .server import desktop_service
        url = service.enter_context(desktop_service(home=args.home, demo=args.demo))
        setup_window(url, on_quit=service.close)
    except Exception as exc:
        service.close()
        print("A-Agent 无法打开调度台：" + str(exc), file=sys.stderr, flush=True)
        show_error(str(exc))
        return 1
    # 系统在主线程继续处理窗口事件，退出通知负责释放服务。
    return 0
