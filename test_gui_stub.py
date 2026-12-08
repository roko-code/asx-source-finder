import sys, os, types, threading, queue, tempfile, pathlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from unittest import mock
class Var:
    def __init__(s,value=None): s.v=value
    def get(s): return s.v
    def set(s,v): s.v=v
tk=mock.MagicMock(); tk.StringVar=Var; tk.IntVar=Var; tk.BooleanVar=Var; tk.DoubleVar=Var
tk.END="end"; tk.LEFT="l"; tk.X="x"; tk.Y="y"; tk.BOTH="b"; tk.W="w"; tk.EW="ew"; tk.NORMAL="normal"; tk.DISABLED="disabled"; tk.RIGHT="r"; tk.VERTICAL="v"
ttk=mock.MagicMock(); mb=mock.MagicMock(); fd=mock.MagicMock()
sys.modules["tkinter"]=tk; sys.modules["tkinter.ttk"]=ttk; sys.modules["tkinter.messagebox"]=mb; sys.modules["tkinter.filedialog"]=fd
tk.ttk=ttk; tk.messagebox=mb; tk.filedialog=fd
import asx_source_finder as F
F.APP_DATA_DIR=pathlib.Path(tempfile.mkdtemp())
root=mock.MagicMock()
app=F.SourceFinderApp(root)
app.code_var.set("gyg"); app.dir_var.set(tempfile.mkdtemp()); app.end_year.set(2026); app.back_years.set(1)

KG=pathlib.Path("/mnt/user-data/uploads/ORG_SDK_Test/reference/known_good")
nom=(KG/"GYG"/"GYG_2026_NOM.pdf").read_bytes()
class Fake:
    def verify_asx_code(s,c,y): return True
    def search_announcements(s,c,y): return [{"headline":"Notice of Annual General Meeting","url":"http://t/nom","reported_size_bytes":900000}] if y==2026 else []
    def fetch_pdf_bytes(s,u): return nom
orig=F.SourceFinder.__init__
def init(self,*a,**k):
    orig(self,*a,**k); self.client=Fake()
F.SourceFinder.__init__=init
app.v_ar.set(False); app.v_cgs.set(False)
class SyncThread:
    def __init__(s,target=None,args=(),daemon=None): s.t=target; s.a=args
    def start(s): s.t(*s.a)
RealThread=F.threading.Thread
F.threading.Thread=SyncThread
app._start()
F.threading.Thread=RealThread
# drain queue the way _poll would
msgs=[]
while True:
    try: msgs.append(app.task_queue.get_nowait())
    except Exception: break
kinds=[m[0] for m in msgs]
print("queue kinds:",sorted(set(kinds)))
done=[m for m in msgs if m[0]=="done"][0][1]
app._finished(done)
print("summary:",app.summary_var.get())
assert done[0]["docs"][0]["verdict"]=="confirmed", done[0]["docs"]
assert pathlib.Path(done[0]["report_file"]).exists()
# thread safety: a log from a non-main thread goes to the queue, not the widget
import threading as _t
res=[]
th=_t.Thread(target=lambda: app._log("from worker","info")); th.start(); th.join()
assert app.task_queue.get_nowait()==("log",("from worker","info")), "worker log not queued"
app._open_report()
print("GUI STUB OK")
