# -*- mode: python ; coding: utf-8 -*-
# 主控端 exe：屏幕墙（Grid 多被控机同看 + 双击焦点键鼠/手柄接管）。
# 直连各被控 agent 的 http://ip:port，不依赖 Node 服务。
from PyInstaller.utils.hooks import collect_all

block_cipher = None

datas = []
binaries = []
hiddenimports = ['PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets', 'PySide6.QtNetwork',
                 # gamepad/padwidget/input 都是函数内惰性 import，显式列出来防漏打
                 'gui.gamepad', 'gui.input', 'gui.tile', 'gui.view',
                 'gui.remote', 'gui.padwidget', 'gui.h264dec_child',
                 'gui.dialogs', 'gui.store', 'gui.wall', 'gui.kbhook',
                 'gui.scan', 'pyaudiowpatch']
# ⛔ 2026-10-09 不再 collect_all('PySide6')：墙只用 QtCore/Gui/Widgets/Network，
#    交给 PyInstaller 自带 hook 精确收集，避免塞进整个 Qt 全家桶。
for _m in ('pyaudiowpatch',):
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
    ['wall_main.py'],
    pathex=['.', 'gui'],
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
    name='ControlWallWall',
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
