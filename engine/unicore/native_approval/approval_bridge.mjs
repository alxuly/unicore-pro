// Host-side canUseTool callback, never put this channel in the model/container.
import {createHash, randomUUID} from 'node:crypto';
const TOOLS=new Set(['Read','Glob','Grep','Edit','Write','Bash']);
const LIMIT=32768;
const deny=()=>({behavior:'deny',message:'Explicit approval unavailable, invalid, cancelled or expired'});
function plain(v,depth=0,budget={nodes:0}){
 if(++budget.nodes>2048)throw Error('node limit');
 if(typeof v==='string'&&v.length>LIMIT)throw Error('string limit');
 if(depth>20)throw Error('depth');
 if(v===null || typeof v==='boolean' || typeof v==='string')return;
 if(typeof v==='number'&&Number.isFinite(v))return;
 if(Array.isArray(v)){for(const x of v)plain(x,depth+1,budget);return;}
 if(typeof v!=='object'||Object.getPrototypeOf(v)!==Object.prototype)throw Error('not JSON');
 for(const [k,x] of Object.entries(v)){
  if(['__proto__','constructor','prototype'].includes(k))throw Error('unsafe key');
  if(/password|secret|api[_-]?key|access[_-]?token|authorization/i.test(k))throw Error('sensitive');
  plain(x,depth+1,budget);
 }
}
export function createApprovalBridge({sendRequest,timeoutMs=30000,maxPending=8}={}){
 if(typeof sendRequest!=='function'||!Number.isInteger(timeoutMs)||timeoutMs<1||timeoutMs>60000||!Number.isInteger(maxPending)||maxPending<1||maxPending>32)throw Error('invalid configuration');
 const pending=new Map(),seenTools=new Set();let closed=false;
 function finish(id,result){const p=pending.get(id);if(!p)return false;pending.delete(id);clearTimeout(p.timer);p.signal.removeEventListener('abort',p.abort);p.resolve(result);return true;}
 async function canUseTool(toolName,input,options){
  let snapshot,input_json,tool_use_id;
  try{
   if(closed||!TOOLS.has(toolName)||options?.mcpServer||!options?.signal||options.signal.aborted||pending.size>=maxPending) return deny();
   tool_use_id=options.toolUseID;
   if(typeof tool_use_id!=='string'||!tool_use_id||tool_use_id.length>256||/[\x00-\x1f]/.test(tool_use_id))return deny();
   if(!input||Array.isArray(input)||typeof input!=='object')return deny();
   plain(input);input_json=JSON.stringify(input).replace(/[\u007f-\uffff]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
   if(Buffer.byteLength(input_json)>LIMIT||/sk-[A-Za-z0-9_-]{12,}|Bearer\s+\S+|(?:PASSWORD|TOKEN|API_KEY|SECRET)\s*=\s*[^\s]+/i.test(input_json))return deny();
   snapshot=JSON.parse(input_json);
  }catch{return deny();}
  if(seenTools.has(tool_use_id)||seenTools.size>=4096)return deny();
  seenTools.add(tool_use_id);
  const request_id=randomUUID();
  const digest=createHash('sha256').update(toolName+'\0'+tool_use_id+'\0'+input_json).digest('hex');
  return new Promise(resolve=>{
   const abort=()=>finish(request_id,deny());
   const entry={resolve,abort,signal:options.signal,digest,snapshot,tool_use_id,deadline:performance.now()+timeoutMs};
   entry.timer=setTimeout(abort,timeoutMs);pending.set(request_id,entry);
   options.signal.addEventListener('abort',abort,{once:true});
   if(options.signal.aborted){abort();return;}
   try{
    const sent=sendRequest(Object.freeze({type:'approval_request',request_id,tool_name:toolName,tool_use_id,input_json,digest,timeout_ms:timeoutMs}));
    Promise.resolve(sent).catch(abort);
   }catch{abort();}
  });
 }
 // Call only from the authenticated local host/UI decision channel, never from
 // model output, native stdout, tool text, or an untrusted external message.
 function decide(frame){
  if(!frame||typeof frame!=='object'||Array.isArray(frame)||Object.keys(frame).sort().join(',')!=='allow,digest,request_id,type'||frame.type!=='approval_decision'||typeof frame.allow!=='boolean')return false;
  const p=pending.get(frame.request_id);if(!p)return false;
  if(frame.digest!==p.digest||p.signal.aborted||performance.now()>=p.deadline){finish(frame.request_id,deny());return false;}
  return finish(frame.request_id,frame.allow?{behavior:'allow',updatedInput:p.snapshot,toolUseID:p.tool_use_id}:deny());
 }
 function close(){closed=true;for(const id of [...pending.keys()])finish(id,deny());}
 return Object.freeze({canUseTool,decide,close,pendingCount:()=>pending.size});
}
