// Exact local dependency, never root/global/NODE_PATH discovery.
import {readFileSync} from 'node:fs';
export const SDK_VERSION='0.3.311';
export async function loadSDK(){
 const base=new URL('./node_modules/@anthropic-ai/claude-agent-sdk/',import.meta.url);
 const metadata=JSON.parse(readFileSync(new URL('package.json',base),'utf8'));
 if(metadata.name!=='@anthropic-ai/claude-agent-sdk'||metadata.version!==SDK_VERSION)
  throw new Error('Native SDK dependency version does not match reviewed pin');
 return import(new URL('core.mjs',base).href);
}
