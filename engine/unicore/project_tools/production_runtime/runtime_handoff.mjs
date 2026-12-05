// Host-owned one-shot metadata pipe; never model/MCP input.
// PRECONDITION: trusted Python owner set O_NONBLOCK, prewrote <=4096 bytes and
// closed its writer before spawn. Node has no portable fcntl API to attest flags.
// This helper is NOT a bounded reader for arbitrary caller-supplied blocking FDs.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
const IMAGE='sha256:ecf79a65543eb81cc58e8a2c35cae080155e2ed05daf71dc0e65beab6b6e7d6b';
const names=['config_dir','config_file','docker','home','node','socket'];
const keys=['cli_version','docker','docker_config','home','image','node','pins','sdk_version','socket','version'];
function fail(){throw Error('Invalid private local runtime metadata');}
function canonical(v){
 if(Array.isArray(v))return '['+v.map(canonical).join(',')+']';
 if(v!==null&&typeof v==='object')return '{'+Object.keys(v).sort().map(k=>canonical(k)+':'+canonical(v[k])).join(',')+'}';
 return JSON.stringify(v).replace(/[\u0080-\uffff]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
}
function local(p){if(typeof p!=='string'||!p.startsWith('/')||p.length>4096||/[\x00-\x1f\x7f\\]/.test(p)||path.posix.normalize(p)!==p)fail();}
export function parseRuntimeMetadata(raw){
 if(!Buffer.isBuffer(raw)||raw.length>4096||raw.length===0)fail();
 let v;try{v=JSON.parse(raw.toString('utf8'));}catch{fail();}
 if(!v||Array.isArray(v)||typeof v!=='object'||Object.keys(v).sort().join('|')!==keys.join('|')||v.version!==1||v.image!==IMAGE||v.cli_version!=='2.1.311'||v.sdk_version!=='0.3.311')fail();
 if(!Buffer.from(canonical(v)).equals(raw))fail(); // Also rejects duplicate keys/noncanonical/trailing frames.
 for(const p of [v.docker,v.node,v.home,v.docker_config])local(p);
 if(typeof v.socket!=='string'||!v.socket.startsWith('unix:///'))fail();local(v.socket.slice(7));
 if(!v.pins||Array.isArray(v.pins)||Object.keys(v.pins).sort().join('|')!==names.join('|'))fail();
 for(const pin of Object.values(v.pins)){
  if(!Array.isArray(pin)||pin.length!==7||pin.slice(0,6).some(x=>typeof x!=='string'||!(/^(0|[1-9][0-9]{0,24})$/).test(x))||typeof pin[6]!=='string'||pin[6]!==''&&!/^[a-f0-9]{64}$/.test(pin[6]))fail();
  Object.freeze(pin);
 }
 Object.freeze(v.pins);return Object.freeze(v);
}
export function readRuntimeMetadata(fd,brokerFd){
 if(!Number.isInteger(fd)||fd<3||fd>1024||fd===brokerFd)fail();
 const parts=[];let total=0;
 try{
  if(!fs.fstatSync(fd).isFIFO())fail();
  while(true){const b=Buffer.alloc(Math.min(1024,4097-total));const n=fs.readSync(fd,b,0,b.length,null);if(n===0)break;total+=n;if(total>4096)fail();parts.push(b.subarray(0,n));}
  return parseRuntimeMetadata(Buffer.concat(parts));
 }finally{fs.closeSync(fd);}
}
export function validateRuntimeForSpawn(v){
 const locations={docker:[v.docker,'executable'],node:[v.node,'executable'],socket:[v.socket.slice(7),'socket'],home:[v.home,'directory'],config_dir:[v.docker_config,'directory'],config_file:[path.join(v.docker_config,'config.json'),'config']};
 if(fs.readdirSync(v.docker_config).sort().join('|')!=='config.json')fail();
 for(const name of names){
  const [p,kind]=locations[name];if(fs.realpathSync(p)!==p)fail();const s=fs.lstatSync(p,{bigint:true});
  if(kind==='directory'&&(!s.isDirectory()||s.uid!==BigInt(process.getuid())||(s.mode&0o777n)!==0o700n))fail();
  if(kind==='socket'&&(!s.isSocket()||![0n,BigInt(process.getuid())].includes(s.uid)))fail();
  let digest='';
  if(kind==='executable'||kind==='config'){
   if(!s.isFile()||s.nlink!==1n||![0n,BigInt(process.getuid())].includes(s.uid))fail();
   if(kind==='executable'&&((s.mode&0o111n)===0n||(s.mode&0o022n)!==0n||s.size>268435456n))fail();
   if(kind==='config'&&(s.uid!==BigInt(process.getuid())||(s.mode&0o777n)!==0o600n||s.size!==3n))fail();
   const fd=fs.openSync(p,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW);let count=0;
   try{const h=crypto.createHash('sha256');while(true){const b=Buffer.alloc(65536);const n=fs.readSync(fd,b,0,b.length,null);if(!n)break;count+=n;if(BigInt(count)>s.size)fail();h.update(b.subarray(0,n));}digest=h.digest('hex');const a=fs.fstatSync(fd,{bigint:true});if(a.ino!==s.ino||a.dev!==s.dev||a.size!==s.size||a.mtimeNs!==s.mtimeNs||a.ctimeNs!==s.ctimeNs)fail();}finally{fs.closeSync(fd);}
   if(kind==='config'&&digest!==crypto.createHash('sha256').update('{}\n').digest('hex'))fail();
  }
  const actual=[s.dev,s.ino,s.mode,s.uid,digest?s.size:0n,digest?s.mtimeNs:0n].map(String).concat(digest);
  if(JSON.stringify(actual)!==JSON.stringify(v.pins[name]))fail();
 }
 return {docker:v.docker,host:v.socket,env:{PATH:'/usr/bin:/bin',HOME:v.home,DOCKER_CONFIG:v.docker_config}};
}
