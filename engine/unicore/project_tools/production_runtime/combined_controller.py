"""Synthetic combined runtime: empty durable auth profile + immutable policy + pipe.
No production login/model entrypoint. Auth volume is retained, never deleted.
"""
import os,select,threading,time
from pathlib import Path
from .auth_lifecycle import Profile,Controller,BoundaryError,strict
from unicore.project_tools.container_transport import spec
class CombinedController:
 def __init__(self,root,*,runtime=None):
  self.root=Path(root);self.profile=None;self.native=None;self.client=None;self.name=None;self.runtime=runtime;self.spec=spec(self.root/'compat-state',runtime=runtime)
  self._busy=threading.RLock();self._stop=threading.Event();self._started=False
 def _check(self):
  if self._stop.is_set():raise BoundaryError('combined runtime cancelled')
 def start(self):
  with self._busy:
   self._check()
   if self._started:raise BoundaryError('single use combined runtime')
   self._started=True
   self.root.mkdir(mode=0o700,exist_ok=True)
   try:
    self.profile=Profile(self.root,new=True,policy_kind='synthetic',runtime=self.runtime);self.profile.create();self._check()
    self.native=Controller(self.profile,'native');self.native.start();self.client=self.native.client;self.name=self.native.name
    deadline=time.monotonic()+3;raw=bytearray()
    while time.monotonic()<deadline:
     self._check()
     if not select.select([self.client.stdout],[],[],.05)[0]:continue
     chunk=os.read(self.client.stdout.fileno(),1)
     if not chunk:raise BoundaryError('carrier startup EOF')
     raw.extend(chunk)
     if len(raw)>1024:raise BoundaryError('carrier startup bound')
     if raw.endswith(b'\n'):
      if strict(raw)!={'type':'ready'}:raise BoundaryError('carrier startup schema')
      return self.name
    raise BoundaryError('carrier startup deadline')
   except BaseException:
    self.close();raise
 def close(self):
  self._stop.set()
  with self._busy:
   return self.native.close() if self.native else not self._started
