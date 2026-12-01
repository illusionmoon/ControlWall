import os, sys, gc
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
os.environ.setdefault("CW_NO_AUTOSTART_ASK","1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT","1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication([])
import gui.wall as WALL
import gui.store as STORE
import gui.view as VIEW
import tempfile
_tmp = tempfile.mkdtemp(prefix="cw_probe_")
STORE.hosts_path = lambda: os.path.join(_tmp,"hosts.json")
STORE.ini_path = lambda: os.path.join(_tmp,"gui.ini")
STORE.save_hosts([{"name":"8802","ip":"10.255.255.1","port":27610,"group":"机房"},
                  {"name":"8803","ip":"10.255.255.2","port":27610,"group":"机房"},
                  {"name":"5555","ip":"10.255.255.3","port":27610,"group":"办公"}])
WALL.CameraTile.start = lambda self,*a,**k: None
win = WALL.CameraWallWindow()
win.reload_cams()
def dump(tag):
    live = list(VIEW._LIVE_THREADS)
    print(tag, "live=", len(live), [(type(t).__name__, t.isRunning()) for t in live], flush=True)
dump("after_reload")
for i in range(5):
    win.rebuild_tiles()
    gc.collect()
dump("after_5_rebuild_gc")
print("importing agent...", flush=True)
import agent.agent as A
print("imported", flush=True)
gc.collect()
dump("after_import_agent")
print(A.set_monitor(0), flush=True)
os._exit(0)
