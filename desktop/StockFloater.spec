# -*- mode: python ; coding: utf-8 -*-
# StockFloater 单文件 exe 打包配置。平时用 build_exe.ps1 打包（它会先生成图标、净化 PATH 再调用本文件），
# 也可以直接：.\.venv\Scripts\pyinstaller.exe --noconfirm --clean StockFloater.spec
#
# 瘦身原则：onefile exe 每次启动都要把包里所有 DLL/数据解压到 %TEMP% 再加载，带得越少启动越快。
# 应用只用 PySide6 的 QtCore / QtGui / QtWidgets；联网走标准库 http.client + ssl（不是 QtNetwork）；
# 托盘和窗口图标用 QPainter 现画，运行时不读任何图片文件（assets\app.ico 只作为 exe 资源图标嵌入）。
# 所以 PyInstaller 的 Qt hook 顺手收集的其他 Qt 库、插件、翻译和 20 MB 的软件 OpenGL 一律剔除。
# 剔除后会检查保留下来的 Qt 二进制的直接依赖是否都还在包里，缺了就让打包失败，不会产出启动即崩的 exe。
# 以后如果代码用到新的 Qt 模块 / 插件（例如读 PNG 以外的图片格式、SVG 图标、QtNetwork），记得改这里。

import os

from PyInstaller.depend import bindepend

PROJECT_DIR = SPECPATH
REPO_ROOT = os.path.dirname(PROJECT_DIR)
ENTRY_SCRIPT = os.path.join(PROJECT_DIR, 'main.py')
APP_NAME = 'StockFloater'
ICON_FILE = os.path.join(PROJECT_DIR, 'assets', 'app.ico')

EXCLUDED_MODULES = [
    # QtNetwork 必须显式排除：PySide6/__init__.py 里有一段条件 import 会把它拖进来，
    # 连带 Qt6Network.dll、tls/networkinformation 插件，以及从 PATH 上捡来的 OpenSSL DLL。
    'PySide6.QtNetwork',
    # 其余没用到的 Qt 模块（多数默认不会被收集，列在这里防止被间接拖入）。
    'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets', 'PySide6.QtSvg', 'PySide6.QtSvgWidgets',
    'PySide6.QtPrintSupport', 'PySide6.QtDBus', 'PySide6.QtConcurrent', 'PySide6.QtSql', 'PySide6.QtTest',
    'PySide6.QtXml', 'PySide6.QtHelp', 'PySide6.QtDesigner', 'PySide6.QtUiTools', 'PySide6.QtQml',
    'PySide6.QtQuick', 'PySide6.QtQuickWidgets', 'PySide6.QtQuickControls2', 'PySide6.QtPdf',
    'PySide6.QtPdfWidgets', 'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets', 'PySide6.QtWebEngineQuick',
    'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets', 'PySide6.QtCharts', 'PySide6.QtDataVisualization',
    'PySide6.QtPositioning', 'PySide6.QtBluetooth', 'PySide6.QtNfc', 'PySide6.QtSensors', 'PySide6.QtSerialPort',
    'PySide6.Qt3DCore', 'PySide6.Qt3DRender',
    # 标准库中 GUI 程序用不到的部分（同样是防护性排除）。
    'tkinter', 'unittest', 'pydoc', 'doctest', 'pdb', 'sqlite3', 'xmlrpc', 'lib2to3', 'curses', 'idlelib',
    'turtle', 'turtledemo', 'ensurepip', 'venv', 'pip', 'setuptools',
    'lzma', '_lzma', 'bz2', '_bz2',
    # 只打包 core + desktop/app，不把服务端代码打进桌面端 exe
    'server', 'server.watcher', 'server.sentinel', 'server.screener', 'server.web_ui',
]

# 仅保留的 Qt 插件（相对 PySide6/plugins/）：
#   platforms/qwindows.dll          Windows 平台插件，没有它 QApplication 无法启动（含输入法支持）
#   styles/qmodernwindowsstyle.dll  windows11 / windowsvista 原生控件风格（消息框、下拉框、滚动条等）
QT_PLUGINS_KEEP = {'platforms/qwindows.dll', 'styles/qmodernwindowsstyle.dll'}
# 仅保留的 Qt 主库（QtCore/QtGui/QtWidgets.pyd 及上面两个插件只依赖这三个）。
QT_LIBS_KEEP = {'qt6core.dll', 'qt6gui.dll', 'qt6widgets.dll'}
# 明确不要的单个文件：软件 OpenGL 兜底渲染器（约 20 MB），纯 QWidget 光栅绘制不会用到。
DROP_FILES = {'pyside6/opengl32sw.dll'}


def _norm(dest):
    return dest.replace('\\', '/').lower()


def _keep_binary(dest):
    d = _norm(dest)
    name = d.rsplit('/', 1)[-1]
    if d in DROP_FILES:
        return False
    if d.startswith('pyside6/plugins/'):
        return d[len('pyside6/plugins/'):] in QT_PLUGINS_KEEP
    if d.startswith('pyside6/qt6') and name.endswith('.dll'):
        return name in QT_LIBS_KEEP
    # Windows 10+ 自带 UCRT；这些副本只会在 PATH 上有 JDK 之类目录时被误收集。
    if '/' not in d and (name == 'ucrtbase.dll' or name.startswith('api-ms-win-')):
        return False
    return True


def _keep_data(dest):
    # Qt 自带的 .qm 翻译：应用没有安装 QTranslator，用不到。
    return not _norm(dest).startswith('pyside6/translations/')


def _check_qt_dependencies(binaries):
    present = {_norm(dest).rsplit('/', 1)[-1] for dest, _src, _typ in binaries}
    missing = []
    for dest, src, _typ in binaries:
        if not _norm(dest).startswith(('pyside6/', 'shiboken6/')):
            continue
        for imported_name, _path in bindepend.get_imports(src):
            lib = os.path.basename(imported_name).lower()
            if lib.startswith(('qt6', 'pyside6', 'shiboken6')) and lib not in present:
                missing.append(f'{dest} -> {imported_name}')
    if 'pyside6/plugins/platforms/qwindows.dll' not in {_norm(dest) for dest, _src, _typ in binaries}:
        missing.append('PySide6/plugins/platforms/qwindows.dll 未被收集')
    if missing:
        raise SystemExit('[StockFloater.spec] 瘦身后缺少 Qt 依赖:\n  ' + '\n  '.join(sorted(set(missing))))


a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[REPO_ROOT, PROJECT_DIR],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDED_MODULES,
    noarchive=False,
    # 2 = 去掉 docstring 和 assert（同 python -OO），包体约小 0.3 MB。
    # 因此运行时逻辑不要依赖 assert 或 __doc__；需要原样行为时改回 0。
    optimize=2,
)

a.binaries = [entry for entry in a.binaries if _keep_binary(entry[0])]
a.datas = [entry for entry in a.datas if _keep_data(entry[0])]
_check_qt_dependencies(a.binaries)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # 本机没有 UPX；而且 UPX 压 Qt DLL 会拖慢启动、容易被杀软误报
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[ICON_FILE],
)
