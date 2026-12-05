// Guard the actual generated SDK argv, before any native process is spawned.
// This is the synthetic-only entrypoint contract, NOT production OAuth readiness.
// Container/policy identity remains enforced by the existing Python controller.
export class LaunchContractError extends Error {
  constructor(code){super(`Native launch contract denied: ${code}`);this.name='LaunchContractError';}
}
const deny=code=>{throw new LaunchContractError(code);};
function parseKnownArgs(args){
  const valued=new Set(['--setting-sources','--permission-mode','--tools','--settings','--output-format','--input-format','--permission-prompt-tool','--max-turns']);
  const bare=new Set(['--verbose','--restricted','--strict-mcp-config','--no-chrome']);
  const parsed=new Map();
  for(let i=0;i<args.length;i++){
    const token=args[i],eq=token.indexOf('='),name=eq<0?token:token.slice(0,eq);
    if(parsed.has(name))deny('duplicate-option');
    if(valued.has(name)){
      if(eq<0&&i+1>=args.length)deny('missing-value');
      // Consume a value as data, even when it resembles another flag.
      parsed.set(name,eq<0?args[++i]:token.slice(eq+1));
    }else if(bare.has(name)&&eq<0){parsed.set(name,true);}
    else deny('unsupported-option');
  }
  return parsed;
}
export function validateNativeLaunchArgs(args){
  if(!Array.isArray(args)||args.length>256||args.some(x=>typeof x!=='string'||x.includes('\0')||x.length>131072)||args.reduce((n,x)=>n+x.length,0)>262144)deny('argv-shape');
  const parsed=parseKnownArgs(args);
  for(const [name,want] of [['--setting-sources',''],['--permission-mode','default'],['--tools',''],['--settings','{"disableAllHooks":true}'],['--output-format','stream-json'],['--input-format','stream-json'],['--max-turns','5'],['--permission-prompt-tool','stdio']]){
    if(parsed.get(name)!==want)deny(name.slice(2));
  }
  for(const name of ['--verbose','--restricted','--strict-mcp-config','--no-chrome'])if(parsed.get(name)!==true)deny(name.slice(2));
  return true;
}
export function syntheticNativeEnvironment(mode){
  if(!['allow','deny','cancel','pending','native-deny','native-pending'].includes(mode))deny('fixture-mode');
  const path=mode==='pending'?'allow':mode==='native-deny'?'deny':mode==='native-pending'?'cancel':mode;
  return Object.freeze({PATH:'/usr/local/bin:/usr/bin:/bin',HOME:'/home/unicore',CLAUDE_CONFIG_DIR:'/auth',ENABLE_TOOL_SEARCH:'false',ANTHROPIC_API_KEY:'unicore-offline-fixture-not-a-real-key',ANTHROPIC_BASE_URL:'https://api.fixture.invalid/'+path,HTTPS_PROXY:'http://127.0.0.1:18081',HTTP_PROXY:'http://127.0.0.1:18081',NODE_EXTRA_CA_CERTS:'/tmp/explicit-fixture-ca.pem',CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:'1'});
}
export function validatedSyntheticLaunch(args,mode){
  validateNativeLaunchArgs(args);
  const env=syntheticNativeEnvironment(mode);
  // Rebuild from fixed values, never inherit SDK/process/user credentials.
  return Object.freeze({args:Object.freeze([...args]),envArgs:Object.freeze(Object.entries(env).map(([key,value])=>`${key}=${value}`))});
}
