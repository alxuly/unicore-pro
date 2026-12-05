"""Public connector mechanics, NOT enabled product egress. Synthetic IO tests only."""
import errno,json,os,select,socket,subprocess,sys,time
from dataclasses import dataclass
from .auth_network_recipe import parse_connect,validated_ips
from .tls_admission import client_hello_sni,verify_peer,Denied

class EgressBlocked(Denied):pass
@dataclass(frozen=True)
class TestIO:
 resolver:object
 socket_factory:object
 poll:object
 clock:object=time.monotonic

def system_resolve_once(host,deadline,cancel):
 """Future resolver: bounded owned process, no thread surviving cancellation.
 Not called by product or fixtures. No credentials/env/config inherited.
 """
 if host not in ('claude.ai','claude.com','platform.claude.com','api.anthropic.com'):raise EgressBlocked('DNS host not allowed')
 if cancel.is_set() or time.monotonic()>=deadline:raise EgressBlocked('DNS cancelled/deadline')
 code="import socket,json,sys;print(json.dumps(sorted(set(x[4][0] for x in socket.getaddrinfo(sys.argv[1],443,socket.AF_UNSPEC,socket.SOCK_STREAM)))))"
 p=subprocess.Popen([sys.executable,'-I','-c',code,host],env={'PATH':'/usr/bin:/bin'},cwd='/',stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
 data=bytearray();os.set_blocking(p.stdout.fileno(),False)
 try:
  while True:
   if cancel.is_set() or time.monotonic()>=deadline:raise EgressBlocked('DNS cancelled/deadline')
   rr,_,_=select.select([p.stdout],[],[],min(.05,deadline-time.monotonic()))
   if rr:
    chunk=os.read(p.stdout.fileno(),4097)
    if not chunk:break
    data.extend(chunk)
    if len(data)>4096:raise EgressBlocked('DNS output bound')
  if p.wait(timeout=min(1,max(.001,deadline-time.monotonic())))!=0:raise EgressBlocked('DNS failure')
  result=json.loads(data)
  if type(result)is not list or not 1<=len(result)<=16 or any(type(x)is not str for x in result):raise EgressBlocked('DNS shape')
  if cancel.is_set() or time.monotonic()>=deadline:raise EgressBlocked('DNS cancelled/deadline')
  return result
 finally:
  if p.poll()is None:
   p.kill();p.wait(timeout=1)
  p.stdout.close()

def connect_public(header,hello,phase,*,cancel,test_io=None,budget=2.0):
 # No product switch enables public I/O. Only explicit bounded synthetic IO seam.
 if type(test_io)is not TestIO:raise EgressBlocked('public egress disabled pending acceptance')
 if type(budget)not in (int,float) or not 0<budget<=5:raise EgressBlocked('connect budget')
 host,port=parse_connect(header,phase);sni,_=client_hello_sni(hello)
 if sni!=host:raise EgressBlocked('CONNECT/SNI mismatch')
 io=test_io;deadline=io.clock()+budget;sock=None
 def check():
  if cancel.is_set() or io.clock()>=deadline:raise EgressBlocked('connect cancelled/deadline')
 try:
  check();answers=io.resolver(host,deadline,cancel);check()
  if type(answers)not in (list,tuple) or not 1<=len(answers)<=16:raise EgressBlocked('DNS answer bound')
  ips=validated_ips(answers) # Conservative IPv4-only; any IPv6/private answer denies.
  ip=ips[0];sock=io.socket_factory(socket.AF_INET,socket.SOCK_STREAM);sock.setblocking(False)
  check();rc=sock.connect_ex((ip,port)) # Exact numeric pin; never resolve again.
  if rc not in (0,errno.EINPROGRESS,errno.EWOULDBLOCK,errno.EALREADY):raise EgressBlocked('connect failure')
  while rc!=0:
   check();_,ready,bad=io.poll([], [sock], [sock],min(.05,max(0,deadline-io.clock())))
   if bad:raise EgressBlocked('connect exceptional')
   if ready:
    rc=sock.getsockopt(socket.SOL_SOCKET,socket.SO_ERROR)
    if rc:raise EgressBlocked('connect socket error')
  check();verify_peer(sock,ip,port);check()
  # Never write TLS or application bytes here. Caller owns returned socket.
  result=sock;sock=None;return result
 finally:
  if sock is not None:sock.close()
