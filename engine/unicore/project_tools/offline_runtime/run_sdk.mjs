import {loadProjectSDK} from '../load_project_sdk.mjs';
const {sdk,z}=await loadProjectSDK();
import{spawn}from'node:child_process';import net from'node:net';import{createInterface}from'node:readline';
import{createProjectMcpAdapter}from'./project_mcp_adapter.mjs';
const [container,mode,fdText,sessionId]=process.argv.slice(2);const fd=Number(fdText);
if(!/^unicore-sdk-[a-f0-9-]{36}$/.test(container)||!['allow','deny','cancel','builtin','builtin-read','unknown'].includes(mode)||!Number.isInteger(fd)||fd<3||fd>1024)throw Error('Driver arguments');
const abortController=new AbortController(),socket=new net.Socket({fd,readable:true,writable:true});
const adapter=createProjectMcpAdapter({sdk,z,socket,sessionId,abortController,timeoutMs:35000});
const env={PATH:'/usr/local/bin:/usr/bin:/bin',HOME:'/Users/alx',DOCKER_CONFIG:'/Users/alx/.unicore-claude-stand-20261115/d'};
const docker='/usr/local/bin/docker',host='unix:///Users/alx/.colima/claude/docker.sock';
let query,done=false,resolveShutdown;const shutdown=new Promise(resolve=>resolveShutdown=resolve);
const input=createInterface({input:process.stdin});input.on('line',line=>{if(line!=='shutdown'){abortController.abort();adapter.client.close();}if(!done)abortController.abort();resolveShutdown();});input.on('close',()=>{abortController.abort();resolveShutdown();});
const deadline=setTimeout(()=>{abortController.abort();adapter.client.close();resolveShutdown();},125000);
const report={type:'driver_complete',mode,callbacks:[],results:[],tool_results:0,tool_errors:[],native_canary_seen:false,source:'offline-native-driver'};
try{
 query=sdk.query({prompt:'Run the deterministic selected-project file workflow.',options:{abortController,cwd:'/workspace',pathToClaudeCodeExecutable:'/usr/local/bin/claude',settingSources:[],tools:[],mcpServers:{project:adapter.server},settings:{disableAllHooks:true},permissionMode:'default',extraArgs:{restricted:null,'strict-mcp-config':null,'no-chrome':null},maxTurns:5,
 canUseTool:async(name,args,options)=>{const response=await adapter.canUseTool(name,args,options);report.callbacks.push({name,behavior:response.behavior});return response;},
 spawnClaudeCodeProcess:options=>{
  const child=spawn(docker,['--host',host,'exec','-i',container,'/usr/bin/env','-i','PATH=/usr/local/bin:/usr/bin:/bin','HOME=/home/unicore','ENABLE_TOOL_SEARCH=false','ANTHROPIC_API_KEY=unicore-offline-fixture-not-a-real-key','ANTHROPIC_BASE_URL=http://127.0.0.1:18080/'+mode,'/usr/local/bin/claude',...options.args],{env,stdio:['pipe','pipe','pipe']});
  child.stderr.on('data',()=>{});const stop=()=>child.kill('SIGTERM');options.signal.addEventListener('abort',stop,{once:true});if(options.signal.aborted)stop();return child;
 }}});
 for await(const message of query){
  if(message.type==='result')report.results.push({subtype:message.subtype,is_error:message.is_error,permission_denials:message.permission_denials??[]});
  if(message.type==='user'&&Array.isArray(message.message?.content)){const items=message.message.content.filter(c=>c.type==='tool_result');report.tool_results+=items.length;report.tool_errors.push(...items.map(c=>c.is_error===true));if(JSON.stringify(items).includes('DUMMY_NOT_A_REAL_CREDENTIAL'))report.native_canary_seen=true;}
 }
}catch(error){report.error=String(error?.message??error).slice(0,200);report.aborted=abortController.signal.aborted;}
finally{query?.close();done=true;report.pending=adapter.client.pending;console.log(JSON.stringify(report));await shutdown;clearTimeout(deadline);adapter.client.close();input.close();if(report.error&&!report.aborted)process.exitCode=1;}
