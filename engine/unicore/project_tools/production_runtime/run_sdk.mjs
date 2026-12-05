import {readRuntimeMetadata,validateRuntimeForSpawn} from './runtime_handoff.mjs';
import {validatedSyntheticLaunch} from './launch_contract.mjs';
import {loadProjectSDK} from '../load_project_sdk.mjs';
const {sdk,z}=await loadProjectSDK();
import{spawn}from'node:child_process';import net from'node:net';import{createInterface}from'node:readline';
import{createProjectMcpAdapter}from'./project_mcp_adapter.mjs';
const [container,mode,fdText,sessionId,runtimeFdText]=process.argv.slice(2);const fd=Number(fdText);
if(!/^unicore-auth-[a-f0-9-]{36}-controller$/.test(container)||!['allow','deny','cancel','pending','native-deny','native-pending'].includes(mode)||!Number.isInteger(fd)||fd<3||fd>1024)throw Error('Driver arguments');
const abortController=new AbortController(),socket=new net.Socket({fd,readable:true,writable:true});
let observedMode=null;
const adapter=createProjectMcpAdapter({sdk,z,socket,sessionId,abortController,timeoutMs:30000,runtimeReady:()=>observedMode==='default'});
const selectedRuntime=runtimeFdText===undefined?null:readRuntimeMetadata(Number(runtimeFdText),fd);
const legacyEnv={PATH:'/usr/local/bin:/usr/bin:/bin',HOME:'/Users/alx',DOCKER_CONFIG:'/Users/alx/.unicore-claude-stand-20261115/d'};
const legacyDocker='/usr/local/bin/docker',legacyHost='unix:///Users/alx/.colima/claude/docker.sock';
let query,done=false,resolveShutdown;const shutdown=new Promise(resolve=>resolveShutdown=resolve);
const input=createInterface({input:process.stdin});input.on('line',line=>{if(line!=='shutdown'){abortController.abort();adapter.client.close();}if(!done)abortController.abort();resolveShutdown();});input.on('close',()=>{abortController.abort();resolveShutdown();});
const deadline=setTimeout(()=>{abortController.abort();adapter.client.close();resolveShutdown();},120000);
const report={type:'driver_complete',mode,callbacks:[],results:[],tool_results:0,tool_errors:[],native_canary_seen:false,source:'offline-native-driver',requested_permission_mode:'default',observed_permission_mode:null};
try{
 query=sdk.query({prompt:'Run the deterministic selected-project file workflow.',options:{abortController,cwd:'/workspace',pathToClaudeCodeExecutable:'/usr/local/bin/claude',settingSources:[],tools:[],mcpServers:{project:adapter.server},settings:{disableAllHooks:true},permissionMode:'default',extraArgs:{restricted:null,'strict-mcp-config':null,'no-chrome':null},maxTurns:5,
 canUseTool:async(name,args,options)=>{
  if(observedMode!=='default'){abortController.abort();return {behavior:'deny',message:'Manual mode not observed'};}
  if(mode==='native-deny'){report.callbacks.push({name,behavior:'deny',stage:'native-admission'});return {behavior:'deny',message:'Explicit synthetic native admission deny'};}
  if(mode==='native-pending'){
   report.native_callback_pending=true;const began=Date.now();
   await new Promise(resolve=>{const stop=()=>resolve();abortController.signal.addEventListener('abort',stop,{once:true});if(abortController.signal.aborted)resolve();else setTimeout(()=>abortController.abort(),500);});
   report.native_pending_ms=Date.now()-began;report.callbacks.push({name,behavior:'deny',stage:'native-admission',interrupted:true});
   return {behavior:'deny',message:'Explicit synthetic pending callback interruption'};
  }
  const response=await adapter.canUseTool(name,args,options);report.callbacks.push({name,behavior:response.behavior});return response;},
 spawnClaudeCodeProcess:options=>{
  const launch=validatedSyntheticLaunch(options.args,mode);
  const {docker,host,env}=selectedRuntime?validateRuntimeForSpawn(selectedRuntime):{docker:legacyDocker,host:legacyHost,env:legacyEnv};
  const child=spawn(docker,['--host',host,'exec','-i',container,'/usr/bin/env','-i',...launch.envArgs,'/usr/local/bin/claude',...launch.args],{env,stdio:['pipe','pipe','pipe']});
  child.stderr.on('data',()=>{});const stop=()=>child.kill('SIGTERM');options.signal.addEventListener('abort',stop,{once:true});if(options.signal.aborted)stop();return child;
 }}});
 for await(const message of query){
  if(message.type==='system'&&message.subtype==='init'){observedMode=message.permissionMode??null;report.observed_permission_mode=observedMode;console.log(JSON.stringify({type:'permission_mode',requested:'default',observed:observedMode}));if(observedMode!=='default'){abortController.abort();throw Error('Manual mode not observed');}}
  if(message.type==='result')report.results.push({subtype:message.subtype,is_error:message.is_error,permission_denials:message.permission_denials??[]});
  if(message.type==='user'&&Array.isArray(message.message?.content)){const items=message.message.content.filter(c=>c.type==='tool_result');report.tool_results+=items.length;report.tool_errors.push(...items.map(c=>c.is_error===true));if(JSON.stringify(items).includes('DUMMY_NOT_A_REAL_CREDENTIAL'))report.native_canary_seen=true;}
 }
}catch(error){report.error=String(error?.message??error).slice(0,200);report.aborted=abortController.signal.aborted;}
finally{query?.close();done=true;report.pending=adapter.client.pending;console.log(JSON.stringify(report));await shutdown;clearTimeout(deadline);adapter.client.close();input.close();if(report.error&&!report.aborted)process.exitCode=1;}
