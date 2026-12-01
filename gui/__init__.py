# -*- coding: utf-8 -*-
"""CameraWall 桌面 GUI —— GUI 架构抄自 C:\\LanRemote\\desktop（而 LanRemote 的
desktop 当年正是抄 CameraWall 原版 camerawall.cpp 的，此处物归原主）。

一一对应关系：
  LanRemote/desktop/wall.py  -> gui/wall.py   （主窗：stack 网格/焦点、setGridN、
                                               rebuildTiles、轮换、右键菜单、Esc/←/→）
  LanRemote/desktop/tile.py  -> gui/tile.py   （瓷砖：paintEvent 三模式、HUD 状态点、
                                               5s 重试、每 3 次失败重建连接、⛶ 放大）
  LanRemote/desktop/store.py -> gui/store.py  （QSettings INI 持久化视图设置）
  LanRemote/desktop/addhost.py / reorder.py -> gui/dialogs.py

画面源差异：LanRemote 连被控端 WS JPEG 流；这里连本机 CameraWall Node 服务
（server.js）的 /stream/<id> MJPEG 流 + REST API。摄像头数据以服务器为
唯一事实来源（网页端 / 桌面端共用一份配置）。
"""
