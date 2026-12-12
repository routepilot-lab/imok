// Exercise the real form's verified discovery receipt and races; no router calls.
const fs = require('node:fs'),
  path = require('node:path'),
  vm = require('node:vm');
const harness = fs
  .readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8')
  .split('(async()=>{')[0];
const cases = String.raw`
(async()=>{
 const nativeExec=mockedFS.exec,nativeRead=mockedFS.read,nativeWrite=mockedFS.write,nativeSet=uci.set;
 let calls=0,writes=0,reply,unreadableStatus=false,malformedStatus=false,transportFailure=false;
 mockedFS.exec=(program,args)=>{
  if(program!=='/usr/libexec/routepilot-ipv6-discover')return nativeExec(program,args);
  calls++;assert.equal(args.length,0);
  if(transportFailure)return Promise.reject(Error('PRIVATE_BACKEND_ERROR'));
  return new Promise(resolve=>{reply=resolve;});
 };
 mockedFS.read=program=>{
  if(program.endsWith('/status.json')){
   if(unreadableStatus)return Promise.reject(Error('fixture unavailable'));
   if(malformedStatus)return Promise.resolve('invalid status');
  }
  return nativeRead(program);
 };
 mockedFS.write=(...args)=>{writes++;return nativeWrite(...args);};
 uci.set=(...args)=>{writes++;return nativeSet(...args);};
 function receipt(edits={}){
  return {ok:true,state:'verified',vnet:netA,ip:'2606:4700:4700::1111',ipv4:current.exit_ip,
   verification:'cloudflare_route',runtime_id:current.runtime_id,generation:current.generation,
   applied_nonce:current.applied_nonce,endpoint_generation:current.endpoint_generation,backend:'masque',time:Date.now()/1000,message:'fixture',...edits};
 }
 async function mount(){
  config.backend='masque';config.ipv6_mode='block';config.exit='usa';
  config.ipv6_proxy_exits=JSON.stringify({[netB]:['2606:4700:4700::1001']});
  delete selections.exit;delete selections._ipv6_proxy_expected;
  current={state:'running',time:Date.now()/1000,exit:'usa',exit_ip:'192.0.2.1',generation:'g1',runtime_id:'r1',applied_nonce:'n1',endpoint_generation:'endpoint1',backend:'masque'};
  location.pathname='/admin/services/routepilot/cloudflare/routing';
  const node=await new View().render([null,null,[],directory]);
  const find=name=>lastMap.children[0].children.find(option=>option.option===name);
  const expected=find('_ipv6_proxy_expected'),exit=find('exit');
  const field={value:selections._ipv6_proxy_expected||'',getValue(){return this.value;},setValue(value){this.value=value;},triggerValidation(){this.validated=this.value;}};
  expected.getUIElement=()=>field;
  const button=node.find(e=>e.tag==='button'&&e.textContent==='自动读取当前出口 IPv6');
  assert.ok(button);return {node,expected,exit,field,button};
 }
 async function begin(form){const pending=form.button.attrs.click();await new Promise(setImmediate);return {pending};}
 function respond(proof,code=0){reply({code,stdout:typeof proof==='string'?proof:JSON.stringify(proof)});}

 let form=await mount();const original=JSON.stringify(config),initialCalls=calls;
 assert.equal(calls,0,'render never starts discovery');assert.equal(writes,0);
 assert.ok(form.node.textContent.includes('不是服务器全部网卡地址'));
 const pending=form.button.attrs.click();assert.equal(form.button.attrs.click(),pending,'duplicate clicks share one request');
 await new Promise(setImmediate);assert.equal(calls,initialCalls+1);assert.equal(form.button.disabled,true);
 respond(receipt());await pending;
 assert.equal(form.field.value,'2606:4700:4700::1111');assert.equal(form.field.validated,form.field.value);
 assert.ok(form.node.textContent.includes('点击「保存并应用」后保存'));
 assert.equal(form.button.disabled,false);assert.equal(JSON.stringify(config),original);assert.equal(writes,0);
 assert.equal(config.ipv6_mode,'block','discovery does not enable proxy mode');
 form=await mount();current.endpoint_generation='';let defaultEndpointJob=await begin(form);
 respond(receipt());await defaultEndpointJob.pending;
 assert.equal(form.field.value,'2606:4700:4700::1111','blank default endpoint generation is valid when both receipts match');

 for(const proof of [
  'not-json',{},receipt({state:'candidate'}),receipt({verification:'native_cloudflare'}),
  receipt({vnet:netB}),receipt({time:Date.now()/1000-31}),receipt({time:Date.now()/1000+60}),
  receipt({runtime_id:''}),receipt({runtime_id:'different'}),receipt({generation:'different'}),
  receipt({applied_nonce:'different'}),receipt({endpoint_generation:'different'}),receipt({backend:'worker'}),receipt({ipv4:'999.1.1.1'}),
  receipt({ip:'192.0.2.1'}),receipt({ip:'fe80::1'}),
  {ok:false,state:'unverified',ip:'2606:4700:4700::1111',candidate:'2606:4700:4700::1111',message:'原生 Cloudflare 出口未通过服务器核验。'},
  {ok:false,state:'needs_permission',message:'请授权 Cloudflare Tunnel Read 后重试。'}
 ]){
  form=await mount();form.field.value='2606:4700:4700::2222';
  const before=JSON.stringify(config),job=await begin(form);respond(proof);await job.pending;
  assert.equal(form.field.value,'2606:4700:4700::2222','unverified/malformed receipt never replaces input');
  assert.equal(JSON.stringify(config),before);assert.equal(writes,0);assert.equal(form.button.disabled,false);
 }
 assert.ok(form.node.textContent.includes('Cloudflare Tunnel Read'));
 form=await mount();transportFailure=true;await form.button.attrs.click();transportFailure=false;
 assert.equal(form.field.value,'');assert.doesNotMatch(form.node.textContent,/PRIVATE_BACKEND_ERROR/);
 form=await mount();let failedJob=await begin(form);respond(receipt(),1);await failedJob.pending;
 assert.equal(form.field.value,'','a nonzero helper response cannot grant verification');

 form=await mount();selections.exit=netB;const beforeUnsaved=calls;
 await form.button.attrs.click();assert.equal(calls,beforeUnsaved);assert.match(form.node.textContent,/出口选择尚未保存/);

 form=await mount();let job=await begin(form),proof=receipt();
 selections.exit=netB;form.exit.onchange({},'main',netB);
 selections.exit='usa';form.exit.onchange({},'main','usa');respond(proof);await job.pending;
 assert.equal(form.field.value,'','switching away and back invalidates the pending receipt');

 form=await mount();job=await begin(form);proof=receipt();
 form.field.value='2606:4700:4700::3333';respond(proof);await job.pending;
 assert.equal(form.field.value,'2606:4700:4700::3333','typing during discovery is never overwritten');

 form=await mount();job=await begin(form);proof=receipt();
 form.expected.onchange({},'main','2606:4700:4700::3333');form.expected.onchange({},'main','');
 respond(proof);await job.pending;assert.equal(form.field.value,'','editing and restoring the same value invalidates receipt');

 form=await mount();job=await begin(form);proof=receipt();config.exit=netB;
 respond(proof);await job.pending;assert.equal(form.field.value,'','saved exit change invalidates receipt');

 form=await mount();job=await begin(form);proof=receipt();current={...current,runtime_id:'r2'};
 respond(proof);await job.pending;assert.equal(form.field.value,'','public runtime change invalidates receipt');

 unreadableStatus=true;form=await mount();job=await begin(form);respond(receipt({verification:'known_address'}));await job.pending;
 assert.equal(form.field.value,'','unreadable public runtime state cannot confirm the receipt');
 unreadableStatus=false;malformedStatus=true;form=await mount();job=await begin(form);respond(receipt());await job.pending;
 assert.equal(form.field.value,'','an available malformed public status cannot confirm receipt');malformedStatus=false;

 form=await mount();selections.exit=netB;form.exit.onchange({},'main',netB);
 form.field.value='2606:4700:4700::4444';form.expected.onchange({},'main',form.field.value);
 selections.exit='usa';form.exit.onchange({},'main','usa');
 job=await begin(form);respond(receipt());await job.pending;
 selections.exit=netB;form.exit.onchange({},'main',netB);
 assert.equal(form.field.value,'2606:4700:4700::4444','discovery preserves the other exit draft');
 assert.equal(writes,0,'discovery/render/selection never writes UCI or request files');
 console.log('IPv6 discovery UI: verified draft fill, receipt checks, permission failures, races and zero configuration writes passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
`;
vm.runInNewContext(
  harness + cases,
  { require, __dirname, console, Buffer, TextEncoder, setImmediate, process },
  { filename: __filename }
);
