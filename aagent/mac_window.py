"""macOS 调度台窗口。用 ctypes 调用系统的 AppKit、WebKit 和 Objective-C 运行时。"""
import ctypes as C
from contextlib import ExitStack
from functools import lru_cache
from typing import Callable, Optional
from urllib.parse import urlsplit


# 只有 64 位 macOS 使用这个入口。Objective-C 对象和选择子都是指针，NSInteger 是 long。
Ptr = C.c_void_p
Integer = C.c_long
UInteger = C.c_ulong
Bool = C.c_bool

# applet 拥有主事件循环。窗口和 Python 委托须持续到系统发出退出通知。
_active_window: Optional[ExitStack] = None


class Point(C.Structure):
    _fields_ = [("x", C.c_double), ("y", C.c_double)]


class Size(C.Structure):
    _fields_ = [("width", C.c_double), ("height", C.c_double)]


class Rect(C.Structure):
    _fields_ = [("origin", Point), ("size", Size)]


class _Block(C.Structure):
    # Apple Blocks ABI 的公共前缀。WebKit 提供的 completionHandler 在回调返回前有效。
    _fields_ = [("isa", Ptr), ("flags", C.c_int), ("reserved", C.c_int), ("invoke", Ptr)]


def _complete(block, arg_type, value):
    invoke = C.CFUNCTYPE(None, Ptr, arg_type)(_Block.from_address(block).invoke)
    invoke(block, value)


class _Cocoa:
    def __init__(self):
        for name in ("AppKit", "WebKit"):
            C.CDLL("/System/Library/Frameworks/%s.framework/%s" % (name, name))
        self.lib = C.CDLL("/usr/lib/libobjc.A.dylib")
        for name, result, arguments in (
            ("objc_getClass", Ptr, [C.c_char_p]),
            ("sel_registerName", Ptr, [C.c_char_p]),
            ("objc_allocateClassPair", Ptr, [Ptr, C.c_char_p, C.c_size_t]),
            ("class_addMethod", Bool, [Ptr, Ptr, Ptr, C.c_char_p]),
            ("objc_registerClassPair", None, [Ptr]),
        ):
            function = getattr(self.lib, name)
            function.restype = result
            function.argtypes = arguments
        self.callbacks = []

    def cls(self, name):
        obj = self.lib.objc_getClass(name.encode("ascii"))
        if not obj:
            raise RuntimeError("系统缺少 %s" % name)
        return obj

    @lru_cache(maxsize=None)
    def selector(self, name):
        return self.lib.sel_registerName(name.encode("ascii"))

    @lru_cache(maxsize=None)
    def _sender(self, result, argtypes):
        # objc_msgSend 必须有完整的函数原型，特别是 Apple 芯片上传值的 NSRect 和 BOOL。
        return C.CFUNCTYPE(result, Ptr, Ptr, *argtypes)(("objc_msgSend", self.lib))

    def send(self, obj, name, *args, result=Ptr):
        # 对象、选择子用 Python int / None 表示，标量和结构体由调用处显式指定类型。
        types = tuple(Ptr if a is None or isinstance(a, int) else type(a) for a in args)
        return self._sender(result, types)(obj, self.selector(name), *args)

    def string(self, value):
        return self.send(self.cls("NSString"), "stringWithUTF8String:", C.c_char_p(value.encode("utf-8")))

    def text(self, obj):
        raw = self.send(obj, "UTF8String", result=C.c_char_p) if obj else None
        return raw.decode("utf-8") if raw else ""

    def method(self, cls, selector, encoding, callback, result, *argtypes):
        imp = C.CFUNCTYPE(result, Ptr, Ptr, *argtypes)(callback)
        if not self.lib.class_addMethod(cls, self.selector(selector), imp, encoding):
            raise RuntimeError("无法注册窗口回调 %s" % selector)
        self.callbacks.append(imp)  # 运行时保存的是函数地址，Python 回调要与窗口同寿。


def _menus(c, app):
    send = c.send
    menu_class = c.cls("NSMenu")
    bar = send(menu_class, "new")

    def menu(title, items):
        title = c.string(title)
        parent = send(bar, "addItemWithTitle:action:keyEquivalent:", title, None, c.string(""))
        sub = send(send(menu_class, "alloc"), "initWithTitle:", title)
        send(parent, "setSubmenu:", sub, result=None)
        for label, action, shortcut in items:
            send(sub, "addItemWithTitle:action:keyEquivalent:",
                 c.string(label), c.selector(action), c.string(shortcut))
        send(sub, "release", result=None)

    menu("A-Agent", [("隐藏 A-Agent", "hide:", "h"), ("退出 A-Agent", "terminate:", "q")])
    menu("编辑", [("撤销", "undo:", "z"), ("重做", "redo:", "Z"), ("剪切", "cut:", "x"),
                ("复制", "copy:", "c"), ("粘贴", "paste:", "v"), ("全选", "selectAll:", "a")])
    menu("窗口", [("最小化", "performMiniaturize:", "m"), ("关闭窗口", "performClose:", "w")])
    send(app, "setMainMenu:", bar, result=None)
    send(bar, "release", result=None)


def _delegate(c, app, window, origin):
    send = c.send

    def allowed(nsurl):
        try:
            parsed = urlsplit(c.text(send(nsurl, "absoluteString")))
            return (parsed.scheme, parsed.netloc) == origin
        except (ValueError, UnicodeError):
            return False

    def trusted_frame(frame):
        return (send(frame, "isMainFrame", result=Bool) and
                allowed(send(send(frame, "request"), "URL")))

    def navigation(_self, _cmd, _view, action, completion):
        permit = bool(send(action, "targetFrame")) and allowed(send(send(action, "request"), "URL"))
        _complete(completion, Integer, 1 if permit else 0)

    def confirm(_self, _cmd, _view, message, frame, completion):
        accepted = False
        if trusted_frame(frame):
            alert = send(c.cls("NSAlert"), "new")
            send(alert, "setMessageText:", message, result=None)
            send(alert, "addButtonWithTitle:", c.string("取消"))
            send(alert, "addButtonWithTitle:", c.string("确定"))
            accepted = send(alert, "runModal", result=Integer) == 1001  # 第二个按钮
            send(alert, "release", result=None)
        _complete(completion, Bool, accepted)

    def choose_folder(_self, _cmd, _view, prompt, _default, frame, completion):
        path = None
        if c.text(prompt) == "AAgentDesktop.chooseProjectFolder" and trusted_frame(frame):
            panel = send(c.cls("NSOpenPanel"), "openPanel")
            send(panel, "setTitle:", c.string("选择项目文件夹"), result=None)
            send(panel, "setCanChooseDirectories:", Bool(True), result=None)
            send(panel, "setCanChooseFiles:", Bool(False), result=None)
            send(panel, "setCanCreateDirectories:", Bool(False), result=None)
            send(panel, "setAllowsMultipleSelection:", Bool(False), result=None)
            if send(panel, "runModal", result=Integer) == 1:
                path = send(send(panel, "URL"), "path")
        _complete(completion, Ptr, path)

    def reopen(_self, _cmd, _event, _reply):
        if send(window, "isMiniaturized", result=Bool):
            send(window, "deminiaturize:", None, result=None)
        send(send(app, "modalWindow") or window, "makeKeyAndOrderFront:", None, result=None)

    def close(_self, _cmd, _notification):
        send(app, "terminate:", None, result=None)

    def quitting(_self, _cmd, _notification):
        global _active_window
        resources, _active_window = _active_window, None
        if resources is not None:
            resources.close()

    cls = c.lib.objc_allocateClassPair(c.cls("NSObject"), b"AAgentDesktopDelegate", 0)
    if not cls:
        raise RuntimeError("窗口已初始化")
    c.method(cls, "windowWillClose:", b"v@:@", close, None, Ptr)
    c.method(cls, "appWillQuit:", b"v@:@", quitting, None, Ptr)
    c.method(cls, "reopen:reply:", b"v@:@@", reopen, None, Ptr, Ptr)
    c.method(cls, "webView:decidePolicyForNavigationAction:decisionHandler:", b"v@:@@@?",
             navigation, None, Ptr, Ptr, Ptr)
    c.method(cls, "webView:runJavaScriptConfirmPanelWithMessage:initiatedByFrame:completionHandler:", b"v@:@@@@?",
             confirm, None, Ptr, Ptr, Ptr, Ptr)
    c.method(cls, "webView:runJavaScriptTextInputPanelWithPrompt:defaultText:initiatedByFrame:completionHandler:",
             b"v@:@@@@@?", choose_folder, None, Ptr, Ptr, Ptr, Ptr, Ptr)
    c.lib.objc_registerClassPair(cls)
    return send(cls, "new")


def show_error(message: str) -> None:
    c = _Cocoa()
    pool = c.send(c.cls("NSAutoreleasePool"), "new")
    app = c.send(c.cls("NSApplication"), "sharedApplication")
    c.send(app, "setActivationPolicy:", Integer(0), result=Bool)
    c.send(app, "activateIgnoringOtherApps:", Bool(True), result=None)
    alert = c.send(c.cls("NSAlert"), "new")
    c.send(alert, "setMessageText:", c.string("A-Agent 无法打开调度台"), result=None)
    c.send(alert, "setInformativeText:", c.string(message), result=None)
    c.send(alert, "addButtonWithTitle:", c.string("好"))
    c.send(alert, "runModal", result=Integer)
    c.send(alert, "release", result=None)
    c.send(pool, "drain", result=None)


def setup_window(url: str, on_quit: Callable[[], None]) -> None:
    """在 applet 主线程中安装窗口后返回。退出时先拆除窗口，再调用一次 on_quit。"""
    global _active_window
    if _active_window is not None:
        raise RuntimeError("窗口已经打开")
    entry = urlsplit(url)
    if entry.scheme != "http" or entry.hostname != "127.0.0.1" or not entry.port or entry.username is not None:
        raise ValueError("桌面窗口需要本机服务地址")
    c = _Cocoa()
    send = c.send
    app = send(c.cls("NSApplication"), "sharedApplication")
    _menus(c, app)
    frame = Rect(Point(0, 0), Size(1140, 760))
    with ExitStack() as resources:
        window = send(send(c.cls("NSWindow"), "alloc"), "initWithContentRect:styleMask:backing:defer:",
                      frame, UInteger(15), UInteger(2), Bool(False))
        if not window:
            raise RuntimeError("无法创建调度台窗口")
        send(window, "setReleasedWhenClosed:", Bool(False), result=None)
        resources.callback(send, window, "release", result=None)
        delegate = _delegate(c, app, window, (entry.scheme, entry.netloc))
        resources.callback(send, delegate, "autorelease")
        send(window, "setTitle:", c.string("A-Agent 调度台"), result=None)
        send(window, "setMinSize:", Size(450, 380), result=None)
        send(window, "setDelegate:", delegate, result=None)
        resources.callback(send, window, "setDelegate:", None, result=None)
        send(window, "center", result=None)

        config = send(c.cls("WKWebViewConfiguration"), "new")
        try:
            # Cookie 不按端口隔离。正式和演示窗口分别配对，各自保有一份会话。
            data_store = send(c.cls("WKWebsiteDataStore"), "nonPersistentDataStore")
            send(config, "setWebsiteDataStore:", data_store, result=None)
            send(config, "setApplicationNameForUserAgent:", c.string("AAgentDesktop"), result=None)
            view = send(send(c.cls("WKWebView"), "alloc"), "initWithFrame:configuration:", frame, config)
        finally:
            send(config, "release", result=None)
        if not view:
            raise RuntimeError("无法创建 WebKit 视图")
        resources.callback(send, view, "release", result=None)
        send(view, "setNavigationDelegate:", delegate, result=None)
        send(view, "setUIDelegate:", delegate, result=None)
        resources.callback(send, view, "setNavigationDelegate:", None, result=None)
        resources.callback(send, view, "setUIDelegate:", None, result=None)
        send(window, "setContentView:", view, result=None)
        resources.callback(send, window, "setContentView:", None, result=None)
        resources.callback(send, view, "stopLoading", result=None)

        # applet 自己处理系统退出；仅接管再打开事件，用于恢复之前最小化的窗口。
        events = send(c.cls("NSAppleEventManager"), "sharedAppleEventManager")
        event_class = C.c_uint32(int.from_bytes(b"aevt", "big"))
        reopen = C.c_uint32(int.from_bytes(b"rapp", "big"))
        send(events, "setEventHandler:andSelector:forEventClass:andEventID:",
             delegate, c.selector("reopen:reply:"), event_class, reopen, result=None)
        resources.callback(send, events, "removeEventHandlerForEventClass:andEventID:", event_class, reopen,
                           result=None)
        center = send(c.cls("NSNotificationCenter"), "defaultCenter")
        send(center, "addObserver:selector:name:object:", delegate, c.selector("appWillQuit:"),
             c.string("NSApplicationWillTerminateNotification"), app, result=None)
        resources.callback(send, center, "removeObserver:", delegate, result=None)

        request_url = send(c.cls("NSURL"), "URLWithString:", c.string(url))
        request = send(c.cls("NSURLRequest"), "requestWithURL:", request_url)
        send(view, "loadRequest:", request)
        send(window, "makeKeyAndOrderFront:", None, result=None)
        send(app, "activateIgnoringOtherApps:", Bool(True), result=None)
        _active_window = ExitStack()
        _active_window.callback(on_quit)
        _active_window.enter_context(resources.pop_all())
