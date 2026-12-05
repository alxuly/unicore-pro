import {randomUUID} from 'node:crypto';
export function strictJSON(text){
 if(typeof text!=='string'||Buffer.byteLength(text)>262144)throw Error('JSON limit');
 let p=0,nodes=0;
 const ws=()=>{while(/[\x20\t\r\n]/.test(text[p]??'!'))p++;};
 const string=()=>{const start=p++;let escape=false;while(p<text.length){const c=text[p++];if(!escape&&c==='"')return JSON.parse(text.slice(start,p));if(!escape&&c==='\\')escape=true;else escape=false;}throw Error('Unterminated string');};
 function value(depth=0){
  if(depth>16||++nodes>8192)throw Error('JSON complexity');ws();const c=text[p];
  if(c==='"')return string();
  if(c==='{'||c==='['){
   p++;ws();const object=c==='{',out=object?Object.create(null):[],end=object?'}':']';
   if(text[p]===end){p++;return out;}
   while(true){
    if(object){if(text[p]!=='"')throw Error('Object key');const key=string();if(Object.hasOwn(out,key)||['__proto__','constructor','prototype'].includes(key))throw Error('Duplicate or unsafe key');ws();if(text[p++]!==':')throw Error('Colon');out[key]=value(depth+1);}
    else out.push(value(depth+1));
    ws();if(text[p]===end){p++;return out;}if(text[p++]!==',')throw Error('Separator');ws();
   }
  }
  const m=/^(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)/.exec(text.slice(p));
  if(!m)throw Error('JSON token');p+=m[0].length;const out=JSON.parse(m[0]);if(typeof out==='number'&&!Number.isFinite(out))throw Error('Nonfinite');return out;
 }
 const out=value();ws();if(p!==text.length)throw Error('Trailing JSON');return out;
}
const uuid=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const schemas={Read:['path','offset','limit'],Edit:['path','expected_sha256','old','new'],Write:['path','expected_sha256','text']};
const ascii=v=>JSON.stringify(v).replace(/[\u007f-\uffff]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
export function validateArguments(tool,args){
 if(!Object.hasOwn(schemas,tool)||!args||typeof args!=='object'||Array.isArray(args)||Object.keys(args).sort().join('|')!==schemas[tool].slice().sort().join('|'))throw Error('Tool schema');
 if(typeof args.path!=='string'||args.path.length>1024||!/^[A-Za-z0-9_. /-]+$/.test(args.path)||args.path.split('/').some(p=>!p||p==='.'||p==='..'||p.trim()!==p))throw Error('Path');
 if(tool==='Read'){if(!Number.isSafeInteger(args.offset)||args.offset<0||!Number.isSafeInteger(args.limit)||args.limit<1||args.limit>32768)throw Error('Read bounds');}
 else {if(typeof args.expected_sha256!=='string'||!/^[a-f0-9]{64}$/.test(args.expected_sha256))throw Error('Hash');for(const key of tool==='Edit'?['old','new']:['text'])if(typeof args[key]!=='string'||Buffer.byteLength(args[key])>16384)throw Error('Text bound');if(tool==='Edit'&&!args.old)throw Error('Empty match');}
}
export function createProjectToolClient({socket,sessionId,onFatal=()=>{},timeoutMs=10000}){
 if(!uuid.test(sessionId)||!Number.isInteger(timeoutMs)||timeoutMs<1||timeoutMs>30000)throw Error('Client config');
 let closed=false,buffer=Buffer.alloc(0),pending=null,count=0;
 function fatal(message){if(closed)return;closed=true;const item=pending;pending=null;if(item){clearTimeout(item.timer);item.reject(Error(message));}socket.destroy();onFatal(message);}
 socket.on('error',()=>fatal('private channel error'));socket.on('end',()=>fatal('private channel EOF'));socket.on('close',()=>fatal('private channel closed'));
 socket.on('data',chunk=>{
  if(closed)return;buffer=Buffer.concat([buffer,chunk]);if(buffer.length>262144)return fatal('response limit');const i=buffer.indexOf(10);if(i<0)return;
  const frame=buffer.subarray(0,i);buffer=buffer.subarray(i+1);if(buffer.length||!pending)return fatal('unexpected extra response');
  try{
   const r=strictJSON(new TextDecoder('utf-8',{fatal:true}).decode(frame));const item=pending;
   if(!r||typeof r!=='object'||r.type!=='project_tool_result'||r.session_id!==sessionId||r.request_id!==item.id||typeof r.ok!=='boolean')throw Error('Response identity');
   const fields=r.ok?['type','session_id','request_id','ok','result']:['type','session_id','request_id','ok','error','uncertain'];
   if(Object.keys(r).sort().join('|')!==fields.sort().join('|'))throw Error('Response shape');
   if(r.ok&&(!r.result||typeof r.result!=='object'||Array.isArray(r.result)))throw Error('Result shape');
   if(!r.ok&&(r.error!=='request_denied_or_failed'||typeof r.uncertain!=='boolean'))throw Error('Error shape');
   if(!r.ok&&r.uncertain)return fatal('uncertain operation; no retry');
   pending=null;clearTimeout(item.timer);
   item.resolve(r.ok?{content:[{type:'text',text:ascii(r.result)}]}:{isError:true,content:[{type:'text',text:'Host denied or rejected this file operation'}]});
  }catch(e){fatal('invalid private response');}
 });
 return {
  async dispatch(tool,input){
   if(closed)throw Error('Client closed');if(pending)throw Error('Concurrent request rejected');if(count>=256)throw Error('Request limit');
   const args=strictJSON(ascii(input));validateArguments(tool,args);
   const id=randomUUID();const request={type:'project_tool',session_id:sessionId,request_id:id,tool,arguments:args};const raw=ascii(request)+'\n';
   if(Buffer.byteLength(raw)>131072)throw Error('Request bound');count++;
   return new Promise((resolve,reject)=>{const timer=setTimeout(()=>fatal('approval timeout'),timeoutMs);pending={id,resolve,reject,timer};socket.write(raw,error=>{if(error)fatal('send failure');});});
  },
  close(){fatal('Host closed client');},
  get pending(){return pending!==null;},get closed(){return closed;}
 };
}
