import os, sys
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
print("A: import PySide6", flush=True)
from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication([])
print("B: import agent.agent", flush=True)
import agent.agent as A
print("C: set_monitor", flush=True)
print(A.set_monitor(0), flush=True)
print("D: done", flush=True)
os._exit(0)
