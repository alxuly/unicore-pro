import {createProjectToolClient,validateArguments} from './project_tool_client.mjs';
// Inject ONLY official pinned SDK exports and its installed zod from trusted host.
export function createProjectMcpAdapter({sdk,z,socket,sessionId,abortController,timeoutMs=10000,runtimeReady=()=>false}){
 const client=createProjectToolClient({socket,sessionId,timeoutMs,onFatal:()=>abortController.abort()});
 const shapes={
  Read:{path:z.string(),offset:z.number().int().nonnegative(),limit:z.number().int().min(1).max(32768)},
  Edit:{path:z.string(),expected_sha256:z.string(),old:z.string(),new:z.string()},
  Write:{path:z.string(),expected_sha256:z.string(),text:z.string()}
 };
 const server=sdk.createSdkMcpServer({name:'project',version:'1.0.0',tools:Object.entries(shapes).map(([name,shape])=>sdk.tool(name,'Host-approved selected-project workspace file operation; no project apply',shape,async args=>{if(runtimeReady()!==true)return {isError:true,content:[{type:'text',text:'Manual mode has not been verified'}]};return client.dispatch(name,args)}))});
 server.tools=Object.keys(shapes).map(name=>({name,permission_policy:'always_ask'}));
 return {server,client,canUseTool:async(name,input,options)=>{
  const prefix='mcp__project__';const tool=typeof name==='string'&&name.startsWith(prefix)?name.slice(prefix.length):'';
  try{if(runtimeReady()!==true)throw Error('Manual mode not verified');if(options?.mcpServer?.source!=='sdk'||options.mcpServer.name!=='project')throw Error('Origin');validateArguments(tool,input);
   // Admission only: actual handler always asks private host PermissionBroker.
   return {behavior:'allow',updatedInput:input};
  }catch{return {behavior:'deny',message:'Only registered selected-project file tools are available'};}
 }};
}
