"""Bounded research duplex carrier; private pipe only, no upstream networking."""
import base64,json,os,select,socket,time,uuid
FRAME=24576;CHUNK=8192;BUFFER=262144;TOTAL=4194304;LIFETIME=150;MAX_CONNECTIONS=16
class ProtocolError(ValueError):pass

def pairs(rows):
 out={}
 for k,v in rows:
  if k in out:raise ProtocolError('duplicate field')
  out[k]=v
 return out

def decode(raw):
 def bad(_):raise ProtocolError('nonfinite')
 if len(raw)>FRAME:raise ProtocolError('frame limit')
 try:v=json.loads(raw,object_pairs_hook=pairs,parse_constant=bad)
 except (ValueError,UnicodeError,RecursionError):raise ProtocolError('invalid frame') from None
 if type(v) is not dict or type(v.get('type')) is not str:raise ProtocolError('frame type')
 if v['type'] in ('ready','stop','stopped'):
  if set(v)!={'type'}:raise ProtocolError('control fields')
  return v
 if set(v)!=({'type','id','seq','data'} if v['type'] in ('connect','data') else {'type','id','seq'}):raise ProtocolError('frame fields')
 if v['type'] not in ('connect','open','data','eof'):raise ProtocolError('frame operation')
 if type(v['id']) is not str or type(v['seq']) is not int or not 0<=v['seq']<=4096:raise ProtocolError('identity/sequence')
 try:
  if str(uuid.UUID(v['id']))!=v['id']:raise ValueError()
 except ValueError:raise ProtocolError('canonical UUID') from None
 if 'data' in v:
  if type(v['data']) is not str:raise ProtocolError('payload type')
  try:v['payload']=base64.b64decode(v['data'],validate=True)
  except ValueError:raise ProtocolError('base64') from None
  if not v['payload'] or len(v['payload'])>CHUNK:raise ProtocolError('chunk size')
 return v

class Pipe:
 def __init__(self,readfd,writefd):
  self.r=readfd;self.w=writefd;os.set_blocking(readfd,False);os.set_blocking(writefd,False)
  self.inbuf=bytearray();self.outbuf=bytearray();self.bytes_in=0;self.bytes_out=0
 def queue(self,kind,ident=None,seq=None,data=None):
  value={'type':kind}
  if ident is not None:value.update(id=ident,seq=seq)
  if data is not None:value['data']=base64.b64encode(data).decode()
  encoded=json.dumps(value,separators=(',',':'),allow_nan=False).encode()+b'\n'
  if len(encoded)>FRAME or len(self.outbuf)+len(encoded)>BUFFER:raise ProtocolError('output queue bound')
  self.outbuf.extend(encoded)
 def read(self):
  try:data=os.read(self.r,8192)
  except BlockingIOError:return []
  if not data:raise ProtocolError('private pipe EOF')
  self.bytes_in+=len(data)
  if self.bytes_in>TOTAL*2:raise ProtocolError('pipe input total')
  self.inbuf.extend(data);frames=[]
  while b'\n' in self.inbuf:
   line,_,rest=self.inbuf.partition(b'\n');self.inbuf=bytearray(rest);frames.append(decode(line))
  if len(self.inbuf)>FRAME:raise ProtocolError('partial frame bound')
  return frames
 def write(self):
  try:n=os.write(self.w,self.outbuf[:8192])
  except BlockingIOError:return
  if n<=0:raise ProtocolError('private write EOF')
  del self.outbuf[:n];self.bytes_out+=n
  if self.bytes_out>TOTAL*2:raise ProtocolError('pipe output total')

class Link:
 def __init__(self,sock):
  self.sock=sock;sock.setblocking(False);self.phase='header';self.header=bytearray();self.pending=bytearray()
  self.sentseq=0;self.recvseq=0;self.local_eof=False;self.remote_eof=False;self.shutdown=False
  self.started=time.monotonic();self.bytes=0
 def account(self,count):
  self.bytes+=count
  if self.bytes>TOTAL:raise ProtocolError('connection byte budget')
 def receive_sequence(self,frame):
  if frame['seq']!=self.recvseq:raise ProtocolError('out of order/replayed frame')
  self.recvseq+=1
 def queue(self,pipe,kind,ident,data=None):
  pipe.queue(kind,ident,self.sentseq,data);self.sentseq+=1
 def flush(self):
  if self.pending:
   try:n=self.sock.send(self.pending[:CHUNK])
   except BlockingIOError:return
   if n<=0:raise ProtocolError('socket write EOF')
   del self.pending[:n]
  if self.remote_eof and not self.pending and not self.shutdown:
   self.sock.shutdown(socket.SHUT_WR);self.shutdown=True
 def close(self):self.sock.close()

def serve():
 pipe=Pipe(0,1);listener=socket.socket();listener.bind(('127.0.0.1',18081));listener.listen(8);listener.setblocking(False)
 links={};retired=set();count=0;total=0;deadline=time.monotonic()+LIFETIME;stop=False
 pipe.queue('ready')
 try:
  while True:
   now=time.monotonic()
   if now>=deadline:raise ProtocolError('lifetime')
   if stop and not pipe.outbuf:break
   read=[pipe.r]+([] if stop else [listener])+[x.sock for x in links.values() if not x.local_eof and x.phase in ('header','stream') and len(pipe.outbuf)<BUFFER-FRAME]
   write=([pipe.w] if pipe.outbuf else [])+[x.sock for x in links.values() if x.pending or (x.remote_eof and not x.shutdown)]
   rr,ww,_=select.select(read,write,[],min(.1,deadline-now))
   if pipe.r in rr:
    for f in pipe.read():
     if f['type']=='stop':
      if links or stop:raise ProtocolError('stop while active')
      stop=True;pipe.queue('stopped');continue
     ident=f.get('id');x=links.get(ident)
     if x is None or ident in retired:raise ProtocolError('unknown/retired identity')
     x.receive_sequence(f)
     if f['type']=='open':
      if x.phase!='wait':raise ProtocolError('unexpected open')
      x.pending.extend(b'HTTP/1.1 200 Connection Established\r\n\r\n');x.phase='stream'
     elif f['type']=='data':
      if x.phase!='stream' or x.remote_eof:raise ProtocolError('data after EOF')
      x.account(len(f['payload']));total+=len(f['payload'])
      if total>TOTAL:raise ProtocolError('aggregate byte budget')
      x.pending.extend(f['payload'])
      if len(x.pending)>BUFFER:raise ProtocolError('socket pending bound')
     elif f['type']=='eof':
      if x.phase!='stream' or x.remote_eof:raise ProtocolError('duplicate EOF')
      x.remote_eof=True
     else:raise ProtocolError('frame state')
   if listener in rr:
    sock,_=listener.accept();count+=1
    if count>MAX_CONNECTIONS:sock.close();raise ProtocolError('connection count')
    links[str(uuid.uuid4())]=Link(sock)
   for ident,x in list(links.items()):
    if now-x.started>30:raise ProtocolError('connection lifetime')
    if x.sock in rr:
     try:data=x.sock.recv(CHUNK)
     except BlockingIOError:continue
     if not data:
      if x.phase!='stream':raise ProtocolError('client header EOF')
      x.local_eof=True;x.queue(pipe,'eof',ident)
     elif x.phase=='header':
      x.header.extend(data)
      if len(x.header)>CHUNK:raise ProtocolError('HTTP header bound')
      if b'\r\n\r\n' in x.header:
       if not x.header.endswith(b'\r\n\r\n'):raise ProtocolError('early pipelining')
       x.queue(pipe,'connect',ident,bytes(x.header));x.phase='wait';x.header.clear()
     else:
      x.account(len(data));total+=len(data)
      if total>TOTAL:raise ProtocolError('aggregate byte budget')
      x.queue(pipe,'data',ident,data)
    if x.sock in ww:x.flush()
    if x.local_eof and x.remote_eof and not x.pending:
     x.close();del links[ident];retired.add(ident)
   if total>TOTAL:raise ProtocolError('aggregate byte budget')
   if pipe.w in ww:pipe.write()
 finally:
  for x in links.values():x.close()
  listener.close()

if __name__=='__main__':serve()
