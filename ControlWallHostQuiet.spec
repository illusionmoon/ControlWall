# -*- mode: python ; coding: utf-8 -*-
# 静默版被控端 exe：面板上只有宏，看不出远控存在；agent 服务照常在进程内运行。
# 与 ControlWallHost.spec 的区别**只有入口脚本**，其余复用同一套依赖与代码。
from PyInstaller.utils.hooks import collect_all

block_cipher = None

datas = []
binaries = []
# 驱动安装器随包分发：让使用者不必自己去 GitHub 找、也不必会开管理员命令行。
# ⚠ 少了这一行，安装引导在打包后必然找不到安装器（开发期靠 build/_icpdrv
#   那份"碰巧能找到"，交付到别人机器上就露馅了 —— 典型的"我这儿好好的"）。
import os as _os
_driver_dir = _os.path.join(_os.path.abspath('.'), 'driver')
if _os.path.isdir(_driver_dir):
    for _f in _os.listdir(_driver_dir):
        datas.append((_driver_dir, 'driver'))

hiddenimports = [
    'pynput.keyboard._win32', 'pynput.mouse._win32',
    'vgamepad.win.vigem_client', 'vgamepad.win.virtual_gamepad',
    'pad', 'macro', 'icp', 'dxcam', 'cv2', 'pyaudiowpatch',
    'agent.fwrule',
    'agent.agent', 'agent.pad', 'agent.macro', 'agent.discovery',
    'agent.autostart', 'agent.icp', 'gui.agent_app', 'gui.agent_quiet',
    'gui.single_instance',
]
# ⛔ 2026-10-09 不再 collect_all('PySide6')：那会把 Qt3D/Qml/Quick/Designer/
#    Pdf/Multimedia/Svg 整个 Qt 全家桶塞进来（打包压缩后 72MB）。被控端 GUI 只用
#    QtCore/Gui/Widgets，交给 PyInstaller 自带的 PySide6 hook 精确收集即可。
#    cv2 保留：PIL 的降采样比 cv2 INTER_AREA 慢 10~20 倍，变化检测每帧必经，
#    去掉会导致观看态 CPU 反升（agent.py 顶部有实测回退记录）。
for _m in ('pynput', 'vgamepad', 'dxcam', 'cv2', 'pyaudiowpatch', 'interception'):
    try:
        tmp = collect_all(_m)
        datas += tmp[0]; binaries += tmp[1]; hiddenimports += tmp[2]
    except Exception:
        pass

# 被控端 GUI 绝不 import 的 Qt 模块：排除掉它们各自的 .pyd/.dll。
_qt_excludes = [
    'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuickWidgets',
    'PySide6.QtPdf', 'PySide6.QtPdfWidgets',
    'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
    'PySide6.Qt3DCore', 'PySide6.Qt3DRender', 'PySide6.Qt3DInput',
    'PySide6.Qt3DAnimation', 'PySide6.Qt3DLogic', 'PySide6.Qt3DExtras',
    'PySide6.QtDesigner', 'PySide6.QtHelp', 'PySide6.QtDBus',
    'PySide6.QtPrintSupport', 'PySide6.QtSvg', 'PySide6.QtSvgWidgets',
    'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets',
    'PySide6.QtWebSockets', 'PySide6.QtWebChannel',
    'PySide6.QtBluetooth', 'PySide6.QtSensors', 'PySide6.QtSerialPort',
    'PySide6.QtPositioning', 'PySide6.QtLocation', 'PySide6.QtCharts',
    'PySide6.QtDataVisualization', 'PySide6.QtXml', 'PySide6.QtTest',
    'PySide6.QtSql', 'PySide6.QtNetworkAuth', 'PySide6.QtStateMachine',
    'PySide6.QtUiTools', 'PySide6.QtRemoteObjects', 'PySide6.QtScxml',
    'PySide6.QtGraphs', 'PySide6.QtHttpServer', 'PySide6.QtLottie',
]
# PIL 只用 JPEG 编码/解码 + resize，AVIF/WebP/色彩管理/Tk 都用不上（~4.7MB）。
_pil_excludes = ['PIL._avif', 'PIL._webp', 'PIL._imagingcms',
                 'PIL._imagingtk', 'PIL._imagingmath', 'PIL._imagingmorph',
                 'PIL._imagingft', 'PIL._imagingtg',
                 ]

# 二进制兜底：QtGui 默认会带软件 OpenGL（opengl32sw.dll 压缩后 ~4MB）与 ANGLE，
#    纯 QWidget 程序用系统光栅后端即可，不需要；其它是上面排除模块的 .dll。
_drop_dll = {
    'opengl32sw.dll', 'd3dcompiler_47.dll', 'libEGL.dll', 'libGLESv2.dll',
    'Qt6Qml.dll', 'Qt6Quick.dll', 'Qt6QuickWidgets.dll', 'Qt6Pdf.dll',
    'Qt6Multimedia.dll', 'Qt6Designer.dll', 'Qt6Help.dll', 'Qt6DBus.dll',
    'Qt6OpenGL.dll', 'Qt6OpenGLWidgets.dll', 'Qt6Svg.dll', 'Qt6PrintSupport.dll',
    'Qt6Sensors.dll', 'Qt6SerialPort.dll', 'Qt6WebSockets.dll',
    'Qt6Charts.dll', 'Qt6DataVisualization.dll', 'Qt6Sql.dll', 'Qt6Xml.dll',
    'Qt6Positioning.dll', 'Qt6Location.dll', 'Qt6Bluetooth.dll',
}


def _keep_binary(name: str) -> bool:
    n = name.replace('\\', '/')
    for d in _drop_dll:
        if n.endswith(d):
            return False
    return True


def _keep_data(name: str) -> bool:
    n = name.replace('\\', '/')
    if '/qml/' in n or '/translations/' in n or n.endswith('.pyi'):
        return False
    return True


a = Analysis(
    ['gui/agent_quiet.py'],
    pathex=['.', 'agent', 'gui'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=_qt_excludes + _pil_excludes,
    noarchive=False,
    optimize=0,
)
# ⛔ 过滤要在 Analysis 之后、EXE 之前：hook 自动收集的 Qt DLL/插件也在 a.binaries
#    里，只滤手工 binaries 漏不掉它们。
a.binaries = [b for b in a.binaries if _keep_binary(b[0])]
a.datas = [d for d in a.datas if _keep_data(d[0])]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ControlWallHostQuiet',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    # PE 版本资源：tools/build.py 每次打包生成 exe_version.txt
    #（裸跑 pyinstaller 没有该文件时优雅跳过）。
    version='exe_version.txt' if __import__('os').path.exists('exe_version.txt') else None,
    codesign_identity=None,
    entitlements_file=None,
)
