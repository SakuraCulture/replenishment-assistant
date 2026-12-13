"""One persistent read-only spawn worker, one running and one latest pending request."""
import multiprocessing as mp
from PySide6.QtCore import QObject,QTimer,Signal
from history_read import worker_main


def _ready_worker(conn, cancel, path, cache):
    # Windows spawn imports the program before reading the request. The first
    # multi-page selection may exceed the pipe buffer. Wait in the event loop,
    # not in Connection.send() on the UI thread.
    conn.send((None, 'ready', None))
    worker_main(conn, cancel, path, cache)


class HistoryReader(QObject):
    def __init__(self,path,cache,parent=None):
        super().__init__(parent);self.path=str(path);self.cache=str(cache);self.generation=0;self.active=None;self.pending=None;self.proc=None;self.conn=None;self.cancel_event=None;self.callbacks={};self.timer=QTimer(self);self.timer.timeout.connect(self.poll)
    def request(self,request,done,error,progress=lambda p:None):
        self.generation+=1;token=self.generation;self.callbacks={token:(done,error,progress)};self.pending=(token,request)
        if self.active:self.cancel_event.set()
        else:self.dispatch()
        return token
    def dispatch(self):
        if self.pending is None:return
        starting = self.proc is None
        if starting:
            ctx = mp.get_context('spawn')
            self.conn, child = ctx.Pipe()
            self.cancel_event = ctx.Event()
            self.proc = ctx.Process(target=_ready_worker,
                                    args=(child, self.cancel_event, self.path, self.cache), daemon=True)
            self.proc.start()
            child.close()
        self.cancel_event.clear()
        self.active, self.pending = self.pending, None
        if not starting:
            self.conn.send(self.active)
        self.timer.start(20)
    def poll(self):
        if self.proc is None:return
        try:
            while self.conn is not None and self.conn.poll():
                token,kind,value=self.conn.recv();callbacks=self.callbacks.get(token)
                if kind=='ready':
                    if self.active and self.active[0] in self.callbacks:
                        self.conn.send(self.active)
                    else:
                        self.active = None
                        self.dispatch()
                    continue
                if kind=='progress':
                    if callbacks:callbacks[2](value)
                    continue
                self.active=None
                if callbacks:
                    self.callbacks.pop(token,None)
                    (callbacks[0] if kind=='done' else callbacks[1])(value)
                self.dispatch()
            if self.proc is not None and not self.proc.is_alive():raise RuntimeError('历史读取进程异常退出，请重试')
        except (EOFError,OSError,RuntimeError) as exc:
            callbacks=list(self.callbacks.values());self.shutdown()
            for cb in callbacks:cb[1](str(exc))
    def cancel(self):
        self.generation+=1;self.pending=None;self.callbacks.clear()
        if self.active:self.cancel_event.set()
    def shutdown(self):
        self.cancel();self.timer.stop()
        if self.proc is not None:
            # Worker reads source only. Stop IPC first, terminate only this owned
            # worker if a noninterruptible JSON read has not reached a boundary.
            try:self.conn.send(None)
            except (OSError,EOFError):pass
            self.proc.join(.15)
            if self.proc.is_alive():self.proc.terminate();self.proc.join(2)
            self.conn.close();self.proc.close()
        self.proc=None;self.conn=None;self.active=None
