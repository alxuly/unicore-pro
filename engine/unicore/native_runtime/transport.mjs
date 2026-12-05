// Offline native transport. This helper has no prompt/run mode.
import {loadSDK} from './load-sdk.mjs';
const {startup}=await loadSDK();
import {spawn,spawnSync} from 'node:child_process';
let input='';
for await (const chunk of process.stdin) {
 input+=chunk;
 if(Buffer.byteLength(input)>8192) throw new Error('Configuration limit');
}
const c=JSON.parse(input);
if(!['auth','handshake'].includes(c.mode) || !/^unicore-sdk-[a-f0-9-]{36}$/.test(c.container_name)
 || !/^sha256:[a-f0-9]{64}$/.test(c.image) || !/^unicore-claude-[a-z0-9-]{1,64}$/.test(c.config_volume)
 || !c.socket.startsWith('unix:///')) throw new Error('Invalid configuration');
const env={PATH:'/usr/local/bin:/usr/bin:/bin',DOCKER_CONFIG:c.docker_config};
if(process.env.HOME) env.HOME=process.env.HOME;
function native(argv) {
 const prep=spawnSync(c.python,[c.lifecycle],{env,input:JSON.stringify({spec:c,name:c.container_name,argv})+'\n',encoding:'utf8',timeout:28000,maxBuffer:16384});
 if(prep.status!==0) throw new Error('Native create preparation unavailable');
 const cid=JSON.parse(prep.stdout).cid;
 if(!/^[a-f0-9]{64}$/.test(cid)) throw new Error('Invalid durable container ID');
 const p=spawn(c.docker,['--host',c.socket,'start','--attach','--interactive',cid],{env,stdio:['pipe','pipe','pipe']});
 p.stderr.on('data',()=>{});
 return p;
}
let result={status:'error',mode:c.mode,user_prompts_sent:0};
try {
 if(c.mode==='auth') {
  const p=native(['auth','status']); p.stdin.end();
  let output='';
  for await(const chunk of p.stdout) {
   output+=chunk;
   if(Buffer.byteLength(output)>16384) throw new Error('Native response limit');
  }
  const exit=p.exitCode ?? await new Promise((resolve,reject)=>{p.once('close',resolve);p.once('error',reject);});
  const a=JSON.parse(output);
  if(![0,1].includes(exit) || typeof a.loggedIn!=='boolean' || typeof a.authMethod!=='string') throw new Error('Invalid native auth response');
  result={...result,status:'ok',auth:{loggedIn:a.loggedIn,authMethod:a.authMethod}};
 } else {
  let warm;
  try {
   warm=await startup({initializeTimeoutMs:20000,options:{
    pathToClaudeCodeExecutable:'/usr/local/bin/claude',cwd:'/workspace',settingSources:[],tools:[],
    permissionMode:'default',settings:{disableAllHooks:true},
    extraArgs:{restricted:null,'strict-mcp-config':null,'no-chrome':null},
    canUseTool:async()=>({behavior:'deny',message:'Offline diagnostic: tool execution prohibited'}),
    spawnClaudeCodeProcess:(opts)=>{
     const p=native(opts.args);
     const write=p.stdin.write.bind(p.stdin);
     p.stdin.write=(chunk,...rest)=>{
      for(const line of String(chunk).split('\n').filter(Boolean)) {
       if(JSON.parse(line).type==='user') throw new Error('Prompts prohibited');
      }
      return write(chunk,...rest);
     };
     // Outer Python supervisor removes the actual container. A client signal
     // alone is never treated as proof that the native process stopped.
     opts.signal.addEventListener('abort',()=>p.kill('SIGTERM'),{once:true});
     return p;
    }
   }});
   result={...result,status:'ok',initialized:true};
  } finally {warm?.close();}
 }
} catch {process.exitCode=1;}
process.stdout.write(JSON.stringify(result)+'\n');
// Outer supervisor owns deterministic container removal even after helper exit.
process.exit(process.exitCode ?? 0);
