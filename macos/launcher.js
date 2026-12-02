// 系统 applet 持有原生事件循环，Python 与窗口、服务都在同一个进程。
ObjC.import("AppKit");
ObjC.bindFunction("dlopen", ["void *", ["char *", "int"]]);
ObjC.bindFunction("dlsym", ["void *", ["void *", "char *"]]);
// 只检查错误指针是否为 0，避免 JXA 把空的 C 字符串转换为 NSString。
ObjC.bindFunction("dlerror", ["unsigned long", []]);
ObjC.bindFunction("CFNumberGetValue", ["bool", ["id", "long", "void *"]]);
ObjC.bindFunction("setenv", ["int", ["char *", "char *", "int"]]);
ObjC.bindFunction("exit", ["void", ["int"]]);

function systemPrefix() {
    const probe = $.NSTask.new;
    probe.launchPath = "/usr/bin/python3";
    probe.arguments = ["-IBS", "-c", "import sys; print(sys.base_prefix)"];
    probe.environment = {PATH: "/usr/bin:/bin"};
    const pipe = $.NSPipe.pipe;
    probe.standardOutput = pipe;
    probe.launch;
    const data = pipe.fileHandleForReading.readDataToEndOfFile;
    probe.waitUntilExit;
    if (probe.terminationStatus !== 0) throw Error("请安装 Xcode 命令行工具后重新打开。");
    return ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding)).trim();
}

function start() {
    const prefix = systemPrefix();
    $.dlerror();
    const runtime = $.dlopen(prefix + "/Python3", 10);  // RTLD_NOW | RTLD_GLOBAL
    if (Number($.dlerror()) !== 0) throw Error("无法载入系统 Python。请检查 Xcode 命令行工具。");
    ObjC.bindFunction("Py_IsInitialized", ["int", []]);
    if ($.Py_IsInitialized()) return;  // 访达再次打开同一个窗口
    ObjC.bindFunction("Py_DecodeLocale", ["void *", ["char *", "void *"]]);
    ObjC.bindFunction("Py_SetPythonHome", ["void", ["void *"]]);
    ObjC.bindFunction("Py_SetProgramName", ["void", ["void *"]]);
    ObjC.bindFunction("Py_InitializeEx", ["void", ["int"]]);
    ObjC.bindFunction("PyRun_SimpleString", ["int", ["char *"]]);
    ObjC.bindFunction("PyEval_SaveThread", ["void *", []]);

    // Python 3.9 的 -IBS 选项。先设置，确保初始化期间也不会执行用户站点或 PYTHONSTARTUP。
    for (const key of ["Py_IsolatedFlag", "Py_IgnoreEnvironmentFlag", "Py_NoUserSiteDirectory",
                       "Py_NoSiteFlag", "Py_DontWriteBytecodeFlag"]) {
        const flag = $.dlsym(runtime, key);
        if (Number($.dlerror()) !== 0 || !$.CFNumberGetValue($(1), 3 /* kCFNumberSInt32Type */, flag))
            throw Error("系统 Python 缺少初始化选项 " + key);
    }
    const context = {
        resources: ObjC.unwrap($.NSBundle.mainBundle.resourcePath),
        args: ObjC.deepUnwrap($.NSProcessInfo.processInfo.arguments).slice(1)
    };
    if ($.setenv("AAG_APP_CONTEXT", JSON.stringify(context), 1) !== 0)
        throw Error("无法准备应用启动参数。");
    $.Py_SetPythonHome($.Py_DecodeLocale(prefix, null));
    $.Py_SetProgramName($.Py_DecodeLocale(prefix + "/bin/python3", null));
    $.Py_InitializeEx(0);
    // 参数和应用路径全部通过 JSON 数据传输。只执行包内固定入口。
    const status = $.PyRun_SimpleString(
        'import json, os, runpy, sys\n' +
        'ctx = json.loads(os.environ.pop("AAG_APP_CONTEXT"))\n' +
        'entry = os.path.join(ctx["resources"], "main.py")\n' +
        'sys.argv = [entry] + ctx["args"]\n' +
        'runpy.run_path(entry, run_name="__main__")');
    $.PyEval_SaveThread();
    if (status !== 0) throw Error("无法启动包内的 A-Agent，请重新构建应用。");
}

function run() {
    try {
        start();
    } catch (error) {
        const alert = $.NSAlert.new;
        alert.messageText = "A-Agent 无法打开调度台";
        const reason = String(error.message || error);
        $.NSFileHandle.fileHandleWithStandardError.writeData($(reason + "\n").dataUsingEncoding($.NSUTF8StringEncoding));
        alert.informativeText = reason;
        alert.runModal;
        $.exit(1);
    }
}
