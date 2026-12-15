// The Android app exposes this channel only to the production workspace origin.
const bridge=window.PersonalAndroid;
const pending=new Map();
let receiveShare;
const nativeVersion=/\bPersonalAssistantAndroid\/(\d+(?:\.\d+)+)\b/.exec(navigator.userAgent)?.[1];
if(bridge || nativeVersion)document.documentElement.classList.add('android-client');
if(nativeVersion){
  for(const link of document.querySelectorAll('.android-update')){
    link.href='/android/check-update';
    link.querySelector('span').textContent='检查更新 · v'+nativeVersion;
  }
}
if(bridge){
  bridge.onmessage=async event=>{
    let data;
    try{data=JSON.parse(event.data);}catch{return;}
    if(data.type==='share'&&receiveShare){
      await receiveShare(data.message);
      bridge.postMessage(JSON.stringify({op:'received',id:data.id}));
      return;
    }
    const request=pending.get(data.id);
    if(!request)return;
    pending.delete(data.id);
    if(data.type==='ok')request.resolve();else request.reject(new Error(data.message||'保存文件失败。'));
  };
}

export function acceptSharedText(callback){
  if(!bridge)return;
  receiveShare=callback;
  bridge.postMessage(JSON.stringify({op:'ready'}));
}

function nativeRequest(op,id,fields={}){
  return new Promise((resolve,reject)=>{
    pending.set(id,{resolve,reject});
    try{bridge.postMessage(JSON.stringify({op,id,...fields}));}
    catch(error){pending.delete(id);reject(error);}
  });
}

export async function saveBlob(blob,name){
  if(!bridge){
    const a=document.createElement('a'),url=URL.createObjectURL(blob);
    a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),2000);
    return;
  }
  const id=crypto.randomUUID();
  await nativeRequest('begin',id,{name,size:blob.size});
  try{
    for(let start=0;start<blob.size;start+=49152){
      const part=new Uint8Array(await blob.slice(start,start+49152).arrayBuffer());
      const data=btoa(String.fromCharCode(...part));
      await nativeRequest('chunk',id,{data});
    }
    await nativeRequest('finish',id);
  }catch(error){
    bridge.postMessage(JSON.stringify({op:'abort',id}));
    throw error;
  }
}
