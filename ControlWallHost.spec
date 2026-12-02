# -*- mode: python ; coding: utf-8 -*-
# 被控端 exe：GUI（带宏管理）+ 进程内 agent（采集/注入/虚拟手柄/本机宏）。
# 不再依赖 Node 服务，纯 PC GUI。
from PyInstaller.utils.hooks import collect_all

block_cipher = None

datas = []
binaries = []
# 驱动安装器随包分发（与 ControlWallHostQuiet.spec 同源）：让使用者不必自己
# 去 GitHub 找、也不必会开管理员命令行。⚠ 少了这段，Host 的「安装内核组件」
# 在打包后必然找不到安装器 —— 之前只有 Quiet spec 有、Host spec 漏了。
import os as _os
_driver_dir = _os.path.join(_os.path.abspath('.'), 'driver')
if _os.path.isdir(_driver_dir):
    for _f in _os.listdir(_driver_dir):
        datas.append((_driver_dir, 'driver'))

hiddenimports = [
    'pynput.keyboard._win32', 'pynput.mouse._win32',
    'vgamepad.win.vigem_client', 'vgamepad.win.virtual_gamepad',
    'pad', 'macro', 'dxcam', 'cv2', 'pyaudiowpatch',
    'agent.fwrule',
    'agent.agent', 'agent.pad', 'agent.macro', 'agent.discovery',
    'agent.autostart', 'gui.gamepad', 'gui.agent_app', 'gui.agent_quiet',
    'gui.single_instance',
]
# ⛔ 2026-10-09 不再 collect_all('PySide6')（被控端 GUI 只用 QtCore/Gui/Widgets，
#    让 PyInstaller 自带 hook 精确收集）。cv2 保留：PIL 降采样慢 10~20 倍，
#    变化检测每帧必经，去掉会导致观看态 CPU 反升。
for _m in ('pynput', 'vgamepad', 'dxcam', 'cv2', 'pyaudiowpatch'):
    try:
        tmp = collect_all(_m)
        datas += tmp[0]; binaries += tmp[1]; hiddenimports += tmp[2]
    except Exception:
        pass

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
_pil_excludes = ['PIL._avif', 'PIL._webp', 'PIL._imagingcms',
                 'PIL._imagingtk', 'PIL._imagingmath', 'PIL._imagingmorph',
                 'PIL._imagingft', 'PIL._imagingtg',
                 ]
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
    return not any(n.endswith(d) for d in _drop_dll)


def _keep_data(name: str) -> bool:
    n = name.replace('\\', '/')
    if '/qml/' in n or '/translations/' in n or n.endswith('.pyi'):
        return False
    return True


a = Analysis(
    ['gui/agent_app.py'],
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
a.binaries = [b for b in a.binaries if _keep_binary(b[0])]
a.datas = [d for d in a.datas if _keep_data(d[0])]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ControlWallHost',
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
