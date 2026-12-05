"""Own synthetic TLS origin, NOT a MITM. No upstream routing or real credentials."""
import json,ssl,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_POST(self):
  n=int(self.headers.get('Content-Length','0'))
  if not 0<n<=2000000:self.send_error(413);return
  body=json.loads(self.rfile.read(n));self.server.requests+=1;self.server.request_seen.set()
  if self.server.hold:
   self.server.release.wait(5);return
  if not self.path.split('?')[0].endswith('/messages'):
   self.send_error(404);return
  msg={'id':'msg_tls_fixture','type':'message','role':'assistant','model':body.get('model','fixture'),'content':[{'type':'text','text':'UNICORE_TLS_FIXTURE_OK'}],'stop_reason':'end_turn','stop_sequence':None,'usage':{'input_tokens':5,'output_tokens':5}}
  if not body.get('stream'):
   data=json.dumps(msg).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
  self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
  def emit(kind,value):self.wfile.write(('event: '+kind+'\ndata: '+json.dumps(value)+'\n\n').encode());self.wfile.flush()
  emit('message_start',{'type':'message_start','message':{**msg,'content':[],'stop_reason':None,'usage':{'input_tokens':5,'output_tokens':0}}})
  emit('content_block_start',{'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}})
  emit('content_block_delta',{'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'UNICORE_TLS_FIXTURE_OK'}})
  emit('content_block_stop',{'type':'content_block_stop','index':0})
  emit('message_delta',{'type':'message_delta','delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':5}})
  emit('message_stop',{'type':'message_stop'})
class FixtureServer(ThreadingHTTPServer):
 daemon_threads=True;block_on_close=False
 def __init__(self,cert,key):
  self.requests=0;self.request_seen=threading.Event();self.release=threading.Event();self.hold=False;self.sni=[];self.tls_versions=[];self.context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);self.context.load_cert_chain(cert,key)
  self.context.set_servername_callback(lambda sslobj,name,ctx:self.sni.append(name))
  from .project_tls_handler import Handler as ProjectHandler
  self.advertised_tools=[]
  super().__init__(('127.0.0.1',0),ProjectHandler)
 def get_request(self):
  raw,addr=self.socket.accept();raw.settimeout(3)
  try:
   tls=self.context.wrap_socket(raw,server_side=True);self.tls_versions.append(tls.version());return tls,addr
  except BaseException:raw.close();raise
