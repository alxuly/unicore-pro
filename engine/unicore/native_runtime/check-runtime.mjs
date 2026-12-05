import {loadSDK,SDK_VERSION} from './load-sdk.mjs';
try {
 const sdk=await loadSDK();
 if(typeof sdk.startup!=='function')throw new Error('Unsupported SDK API');
 console.log(JSON.stringify({ready:true,sdk_version:SDK_VERSION,model_requests:0}));
}catch {
 console.log(JSON.stringify({ready:false,reason:'Pinned local SDK dependency is missing or invalid',model_requests:0}));
 process.exitCode=1;
}
