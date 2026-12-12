// Drive actual account/routing/overview refreshes with fake deadlines and deferred RPCs.
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const harness = fs.readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8').split('(async()=>{')[0];
const cases = String.raw`
(async()=>{
 let timerId=0;const timers=new globalThis.Map(),requests=[],unhandled=[];
 viewTimers.setTimeout=(fn,ms)=>{const id=++timerId;timers.set(id,{fn,ms});return id;};
 viewTimers.clearTimeout=id=>timers.delete(id);
 const nativeExec=mockedFS.exec,nativeSet=uci.set,nativeWrite=mockedFS.write;let writes=0;
 mockedFS.exec=(program,args)=>{
  if(program!=='/usr/libexec/routepilot-exits')return nativeExec(program,args);
  assert.equal(args.length,0);
  return new Promise((resolve,reject)=>requests.push({resolve,reject}));
 };
 uci.set=(...args)=>{writes++;return nativeSet(...args);};
 mockedFS.write=(...args)=>{writes++;return nativeWrite(...args);};
 const unhandledListener=error=>unhandled.push(error);
 process.on('unhandledRejection',unhandledListener);
 function expire(){
  assert.equal(timers.size,1);const entry=[...timers.values()][0];
  assert.equal(entry.ms,19000);entry.fn();
 }
 function response(request,value,code=0){request.resolve({code,stdout:typeof value==='string'?value:JSON.stringify(value)});}
 async function mount(leaf){
  const initial=requests.length;
  location.pathname='/admin/services/routepilot/'+(leaf==='overview'?leaf:'cloudflare/'+leaf);
  delete selections.exit;
  const node=await new View().render([null,null,[],{...directory,read_at:Date.now(),last_success_at:Date.now()}]);
  await new Promise(setImmediate);
  requests.slice(initial).forEach(request=>response(request,{available:true,networks:directory.networks,time:Date.now()/1000}));
  await new Promise(setImmediate);
  return {node,action:leaf==='overview'
   ?node.find(e=>e.tag==='button'&&e.textContent==='刷新出口目录')
   :lastMap.children[0].children.find(option=>option.option===(leaf==='account'?'_account_check':'_discover')),
   leaf};
 }
 function click(form){return form.leaf==='overview'?form.action.attrs.click():form.action.onclick();}
 let form=await mount('routing'),before=JSON.stringify(config),calls=requests.length;
 const pending=click(form);assert.equal(click(form),pending,'same refresh remains single-flight');
 await new Promise(setImmediate);assert.equal(requests.length,calls+1);
 assert.ok(form.node.textContent.includes('最长约 18 秒'));
 const old=requests.at(-1);selections.exit=netB;selections.lan_mode='global';
 expire();await pending;
 assert.ok(form.node.textContent.includes('读取账户出口超时'));
 assert.ok(!form.node.textContent.includes('没有返回可选网络'));
 assert.equal(timers.size,0);assert.equal(requests.length,calls+1,'timeout does not start a UI retry');
 assert.equal(selections.exit,netB);assert.equal(selections.lan_mode,'global');
 const retry=click(form);await new Promise(setImmediate);assert.equal(requests.length,calls+2);
 const fresh=requests.at(-1);selections.exit='cccccccc-cccc-4ccc-8ccc-cccccccccccc';
 response(old,{available:true,networks:[{id:netA,name:'Late old account'}],time:Date.now()/1000});
 await new Promise(setImmediate);
 assert.ok(!form.node.textContent.includes('Late old account'),'late RPC cannot overwrite the next refresh');
 response(fresh,{available:true,networks:[{id:netA,name:'New account result'}],time:Date.now()/1000});await retry;
 assert.ok(form.node.textContent.includes('New account result'));
 assert.equal(selections.exit,'cccccccc-cccc-4ccc-8ccc-cccccccccccc');
 assert.equal(selections.lan_mode,'global');assert.equal(JSON.stringify(config),before);assert.equal(writes,0);

 // Expired requests retain rejection handlers and cannot poison a later result.
 const abandoned=click(form);await new Promise(setImmediate);const lateFailure=requests.at(-1);
 expire();await abandoned;lateFailure.reject(Error('PRIVATE_LATE_FAILURE'));await new Promise(setImmediate);
 assert.deepEqual(unhandled,[]);assert.ok(!form.node.textContent.includes('PRIVATE_LATE_FAILURE'));

 const errors={timeout:'读取账户出口超时',client_unavailable:'WARP 客户端暂未返回目录',format_changed:'出口目录格式无法识别'};
 for(const leaf of ['account','routing','overview']){
  for(const [error_code,message] of Object.entries(errors)){
   form=await mount(leaf);const snapshot=JSON.stringify(config),job=click(form);await new Promise(setImmediate);
   if(leaf==='overview')assert.equal(form.action.disabled,true);
   response(requests.at(-1),{available:false,networks:[],error_code,message:'PRIVATE_RAW_BACKEND',time:Date.now()/1000,attempts:2});
   await job;
   assert.ok(form.node.textContent.includes(message),leaf+' reports '+error_code);
   assert.ok(!form.node.textContent.includes('PRIVATE_RAW_BACKEND'));
   assert.ok(!form.node.textContent.includes('没有返回可选网络'),leaf+' failure is not an empty account');
   if(leaf==='overview')assert.equal(form.action.disabled,false);
   assert.equal(timers.size,0);assert.equal(JSON.stringify(config),snapshot);assert.equal(writes,0);
  }
 }
 form=await mount('account');let job=click(form);await new Promise(setImmediate);
 const checkButton=form.node.find(e=>e.tag==='button'&&e.textContent==='检查账户');
 assert.ok(checkButton);assert.equal(checkButton.disabled,true);
 expire();await job;assert.equal(checkButton.disabled,false,'stalled account check releases its button');
 assert.ok(form.node.textContent.includes('读取账户出口超时'));
 job=click(form);await new Promise(setImmediate);
 response(requests.at(-1),{available:true,networks:[],time:Date.now()/1000});await job;
 assert.ok(form.node.textContent.includes('没有返回可选网络'),'successful empty response is distinct from failure');
 assert.ok(!form.node.textContent.includes('读取账户出口超时'));

 for(const value of ['not-json',{available:false,networks:[{id:netA,name:'candidate'}],error_code:'timeout'},
  {available:true,networks:[{id:'not-a-uuid',name:'invalid'}]},
  {available:true,networks:[{id:netA,name:'first'},{id:netA,name:'duplicate'}]}]){
  form=await mount('routing');job=click(form);await new Promise(setImmediate);
  response(requests.at(-1),value);await job;
  assert.ok(form.node.textContent.includes('出口目录格式无法识别'));
 }
 assert.equal(writes,0);assert.deepEqual(unhandled,[]);
 process.removeListener('unhandledRejection',unhandledListener);
 console.log('Directory UI: 19s deadline, released buttons, manual retry, late RPC isolation, structured errors and unchanged drafts/config passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
`;
vm.runInNewContext(harness+cases,{require,__dirname,console,Buffer,TextEncoder,setImmediate,process},{filename:__filename});
