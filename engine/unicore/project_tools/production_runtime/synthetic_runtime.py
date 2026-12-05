import subprocess,threading,json
from .combined_controller import CombinedController
from .duplex_relay import DuplexRelay,SyntheticTLSOnly
from .tls_fixture_server import FixtureServer
from unicore.project_tools.container_transport import docker,env
class SyntheticRuntime:
 def __init__(self,root,*,runtime=None):
  self.native=CombinedController(root,runtime=runtime);self.spec=self.native.spec;self.root=root
  self.stop=threading.Event();self.cancel=threading.Event();self.thread=None;self.server=None;self.serverthread=None;self.errors=[];self.boundary={}
 def start(self):
  name=self.native.start()
  probe="""import os,json,hashlib
from pathlib import Path
p=Path('/etc/claude-code/managed-settings.json');before=p.read_bytes();denied=False
try:
 with p.open('ab') as f:f.write(b'X')
except OSError:denied=True
print(json.dumps({'uid':os.getuid(),'policy_sha':hashlib.sha256(p.read_bytes()).hexdigest(),'policy_write_denied':denied,'root_marker_visible':Path('/auth/.unicore-profile-marker').exists()}))
"""
  v=docker(self.spec,['exec',name,'python3','-I','-c',probe])
  if v.returncode:raise RuntimeError('native boundary probe failed')
  result=json.loads(v.stdout)
  if result!={'uid':1001,'policy_sha':self.native.profile.policy.sha,'policy_write_denied':True,'root_marker_visible':False}:raise RuntimeError('native immutable boundary mismatch')
  self.boundary['native']=result
  trust=self.root/'test-trust';trust.mkdir(mode=0o700)
  (trust/'openssl.cnf').write_text('[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=api.fixture.invalid\n[ext]\nsubjectAltName=DNS:api.fixture.invalid\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n')
  subprocess.run(['/usr/bin/openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-keyout',str(trust/'key.pem'),'-out',str(trust/'ca.pem'),'-config',str(trust/'openssl.cnf')],check=True,capture_output=True,timeout=10,env=env(self.spec) if self.native.runtime is not None else None)
  (trust/'key.pem').chmod(0o600)
  v=docker(self.spec,['exec',name,'python3','-I','-c','from pathlib import Path;import sys;Path("/tmp/explicit-fixture-ca.pem").write_text(sys.argv[1])',(trust/'ca.pem').read_text()])
  if v.returncode:raise RuntimeError('synthetic trust setup failed')
  self.server=FixtureServer(str(trust/'ca.pem'),str(trust/'key.pem'));self.serverthread=threading.Thread(target=self.server.serve_forever);self.serverthread.start()
  self.relay=DuplexRelay(self.native.client.stdout,self.native.client.stdin,synthetic_policy=SyntheticTLSOnly('api.fixture.invalid',self.server.server_port))
  def run():
   try:self.relay.run(self.stop,self.cancel)
   except Exception as e:self.errors.append(type(e).__name__)
  self.thread=threading.Thread(target=run);self.thread.start();return name
 def verify_worker(self,transport):
  probe="""import os,json
from pathlib import Path
print(json.dumps({'auth_visible':Path('/auth').exists(),'policy_visible':Path('/etc/claude-code/managed-settings.json').exists(),'socket_visible':Path('/var/run/docker.sock').exists(),'api_env':'ANTHROPIC_API_KEY' in os.environ}))
"""
  v=docker(transport.spec,['exec',transport.name,'python3','-I','-c',probe])
  if v.returncode:raise RuntimeError('worker boundary probe failed')
  result=json.loads(v.stdout)
  if result!={'auth_visible':False,'policy_visible':False,'socket_visible':False,'api_env':False}:raise RuntimeError('worker credential boundary mismatch')
  self.boundary['worker']=result
 def cleanup_report(self):
  controller=self.native.native
  stage=getattr(controller,'cleanup_stage','pre_native')
  kind=getattr(controller,'cleanup_error',None)
  stages={'not_started','pre_native','attach','runtime','journal','inspect','stop_journal','remove','absence','retired'}
  kinds={None,'BoundaryError','JournalError','TimeoutExpired','OSError','ValueError','PermissionError','FileNotFoundError','AttachCleanupUncertain'}
  return {'stage':stage if stage in stages else 'unknown','error_type':kind if kind in kinds else 'unknown'}
 def close(self):
  clean=True;self.stop.set()
  if self.thread:
   self.thread.join(2)
   if self.thread.is_alive():self.cancel.set();self.thread.join(2)
   clean=not self.thread.is_alive()
  try:clean=self.native.close() and clean
  finally:
   if self.server:self.server.shutdown();self.server.server_close()
   if self.serverthread:self.serverthread.join(2);clean=not self.serverthread.is_alive() and clean
  return clean
