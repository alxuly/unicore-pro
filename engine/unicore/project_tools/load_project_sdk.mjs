// Reviewed package-local pins only. No root/global/NODE_PATH discovery or fallback.
import {readFileSync} from 'node:fs';
export async function loadProjectSDK(){
 const runtime=new URL('../native_runtime/',import.meta.url);
 const sdkBase=new URL('node_modules/@anthropic-ai/claude-agent-sdk/',runtime);
 const zodBase=new URL('node_modules/zod/',runtime);
 const sdkMeta=JSON.parse(readFileSync(new URL('package.json',sdkBase),'utf8'));
 const zodMeta=JSON.parse(readFileSync(new URL('package.json',zodBase),'utf8'));
 if(sdkMeta.name!=='@anthropic-ai/claude-agent-sdk'||sdkMeta.version!=='0.3.311'||zodMeta.name!=='zod'||zodMeta.version!=='4.6.7')
  throw Error('Project SDK local dependency pins do not match');
 // Dependency metadata is checked before executing either dependency module.
 const {loadSDK}=await import(new URL('load-sdk.mjs',runtime).href);
 const sdk=await loadSDK(); // existing reviewed loader imports package-local core.mjs
 const {z}=await import(new URL('index.js',zodBase).href);
 return {sdk,z};
}
