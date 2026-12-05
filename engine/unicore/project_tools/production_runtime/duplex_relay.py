"""Full-duplex research relay. Public production connector is not implemented."""
import socket,select,time
from .duplex_carrier import Pipe,ProtocolError,BUFFER,FRAME,CHUNK,TOTAL,LIFETIME,MAX_CONNECTIONS
from .auth_network_recipe import parse_connect
from .tls_admission import client_hello_sni,NeedMore,verify_peer

class SyntheticTLSOnly:
 """Explicit localhost synthetic endpoint policy. Not accepted production config."""
 def __init__(self,host,port):
  if host!='api.fixture.invalid' or type(port) is not int or not 1024<=port<=65535:raise ProtocolError('synthetic endpoint')
  self.host=host;self.port=port;self.last_header=None
 def connect_header(self,header):
  expected=('CONNECT '+self.host+':443 HTTP/1.1\r\n').encode()
  if not header.startswith(expected):raise ProtocolError('synthetic host only')
  hosts=[line.partition(b':')[2].strip(b' ') for line in header.split(b'\r\n') if line.partition(b':')[0].lower()==b'host']
  if hosts!=[(self.host+':443').encode()]:raise ProtocolError('synthetic Host mismatch')
  # Actual native TLS fixture sends Keep-Alive; normalize only this exact
  # optional hop-by-hop header in the EXPLICIT synthetic policy, never forward it.
  checked=header.replace(b'\r\nProxy-Connection: Keep-Alive\r\n',b'\r\nProxy-Connection: close\r\n')
  parse_connect(checked.replace(self.host.encode(),b'claude.ai'),'login')
  self.last_header={'target':'api.fixture.invalid:443','proxy_connection':'Keep-Alive' if b'\r\nProxy-Connection: Keep-Alive\r\n' in header else 'close_or_absent'}
 def admit(self,hello):
  hostname,consumed=client_hello_sni(hello)
  if hostname!=self.host:raise ProtocolError('SNI mismatch')
  # Fixture peer numeric loopback, explicitly NOT a production publicIP policy.
  sock=socket.create_connection(('127.0.0.1',self.port),timeout=1)
  try:verify_peer(sock,'127.0.0.1',self.port);sock.setblocking(False);return sock
  except BaseException:sock.close();raise

class HostLink:
 def __init__(self):
  self.sock=None;self.hello=bytearray();self.pending=bytearray();self.inseq=1;self.outseq=0
  self.client_eof=False;self.server_eof=False;self.shutdown=False;self.started=time.monotonic();self.bytes=0
 def close(self):
  if self.sock:self.sock.close()
 def account(self,n):
  self.bytes+=n
  if self.bytes>TOTAL:raise ProtocolError('connection bytes')
 def queue(self,pipe,kind,ident,data=None):pipe.queue(kind,ident,self.outseq,data);self.outseq+=1

class DuplexRelay:
 def __init__(self,reader,writer,*,synthetic_policy=None):
  if synthetic_policy is not None and type(synthetic_policy) is not SyntheticTLSOnly:raise ProtocolError('explicit synthetic policy required')
  self.policy=synthetic_policy;self.pipe=Pipe(reader.fileno(),writer.fileno());self.used=False;self.links={};self.retired=set()
  self.connections=0;self.total=0;self.completed=False;self.error=None
 def run(self,stop,cancel):
  if self.used:raise ProtocolError('single use relay')
  self.used=True;deadline=time.monotonic()+LIFETIME;stopping=False
  try:
   while True:
    now=time.monotonic()
    if cancel.is_set():raise ProtocolError('cancelled')
    if now>=deadline:raise ProtocolError('relay lifetime')
    if stop.is_set() and not self.links and not stopping:
     self.pipe.queue('stop');stopping=True
    read=[self.pipe.r]+[x.sock for x in self.links.values() if x.sock and not x.server_eof and len(self.pipe.outbuf)<BUFFER-FRAME]
    write=([self.pipe.w] if self.pipe.outbuf else [])+[x.sock for x in self.links.values() if x.sock and (x.pending or x.client_eof and not x.shutdown)]
    rr,ww,_=select.select(read,write,[],min(.05,deadline-now))
    if self.pipe.r in rr:
     frames=self.pipe.read()
     for index,f in enumerate(frames):
      if f['type']=='stopped':
       if not stopping or self.links or index!=len(frames)-1 or self.pipe.inbuf:raise ProtocolError('unexpected stop acknowledgement')
       self.completed=True;return
      ident=f.get('id')
      if f['type']=='connect':
       if stopping or ident in self.links or ident in self.retired or f['seq']!=0:raise ProtocolError('connect identity')
       self.connections+=1
       if self.connections>MAX_CONNECTIONS:raise ProtocolError('connection count')
       if self.policy is None:raise ProtocolError('production egress disabled')
       self.policy.connect_header(f['payload']);x=HostLink();self.links[ident]=x;x.queue(self.pipe,'open',ident);continue
      x=self.links.get(ident)
      if x is None or f['seq']!=x.inseq:raise ProtocolError('unknown/replayed/out-of-order')
      x.inseq+=1
      if f['type']=='data':
       if x.client_eof:raise ProtocolError('data after client EOF')
       data=f['payload'];x.account(len(data));self.total+=len(data)
       if self.total>TOTAL:raise ProtocolError('aggregate byte limit')
       if x.sock is None:
        x.hello.extend(data)
        if len(x.hello)>65536:raise ProtocolError('hello bound')
        try:client_hello_sni(bytes(x.hello))
        except NeedMore:continue
        x.sock=self.policy.admit(bytes(x.hello)) # Peer verified before first send.
        x.pending.extend(x.hello);x.hello.clear()
       else:x.pending.extend(data)
       if len(x.pending)>BUFFER:raise ProtocolError('upstream pending bound')
      elif f['type']=='eof':
       if x.client_eof or x.sock is None:raise ProtocolError('duplicate/early EOF')
       x.client_eof=True
      else:raise ProtocolError('unexpected carrier frame')
    for ident,x in list(self.links.items()):
     if now-x.started>30:raise ProtocolError('connection lifetime')
     if x.sock in ww:
      if x.pending:
       try:n=x.sock.send(x.pending[:CHUNK])
       except BlockingIOError:n=None
       if n is not None:
        if n<=0:raise ProtocolError('upstream write EOF')
        del x.pending[:n]
      if x.client_eof and not x.pending and not x.shutdown:x.sock.shutdown(socket.SHUT_WR);x.shutdown=True
     if x.sock in rr:
      try:data=x.sock.recv(CHUNK)
      except BlockingIOError:continue
      if data:
       x.account(len(data));self.total+=len(data)
       if self.total>TOTAL:raise ProtocolError('aggregate byte limit')
       x.queue(self.pipe,'data',ident,data)
      else:x.server_eof=True;x.queue(self.pipe,'eof',ident)
     if x.client_eof and x.server_eof and not x.pending:
      x.close();del self.links[ident];self.retired.add(ident)
    if self.total>TOTAL:raise ProtocolError('aggregate byte limit')
    if self.pipe.w in ww:self.pipe.write()
  except BaseException as error:
   self.error=type(error).__name__+': '+str(error)[:120];raise
  finally:
   for x in self.links.values():x.close()
   self.links.clear()
