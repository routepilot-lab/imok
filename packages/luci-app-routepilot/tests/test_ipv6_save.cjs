// Exercise IPv6 prerequisites before any form/UCI write, including device dialogs.
const fs = require('node:fs'),
  path = require('node:path'),
  vm = require('node:vm');
const harness = fs
  .readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8')
  .split('(async()=>{')[0];
const cases = String.raw`
(async()=>{
 const steps=[], policies=[];
 uci.get=(c,s,k)=>{const row=s==='main'?config:policies.find(p=>p['.name']===s);return k==null?row:row?.[k];};
 uci.sections=()=>policies;
 uci.save=async()=>{steps.push('uci.save');};
 const exec=mockedFS.exec;
 const required=['forwarding','lan','offload','nat66'];
 let failed='offload', malformed=false, rejected=false, altered='';
 mockedFS.exec=(program,args)=>{
  if(args[0]==='rules-info')return Promise.resolve({code:0,stdout:'{}'});
  if(program!=='/usr/libexec/routepilot-ipv6-preflight')return exec(program,args);
  assert.equal(args.length,0);steps.push('ipv6-preflight');
  if(rejected)return Promise.reject(Error('PRIVATE_BACKEND_FAILURE'));
  let checks=[{id:'exit',ok:false}].concat(required.map(id=>({id,ok:id!==failed})));
  if(altered==='missing')checks=checks.filter(check=>check.id!=='offload');
  if(altered==='duplicate')checks.push({id:'offload',ok:true});
  return Promise.resolve({code:0,stdout:malformed?'not-json':JSON.stringify({
   ok:false,state:altered==='unavailable'?'unavailable':'needs_setup',checks
  })});
 };
 Map.prototype.save=async function(callback){
  steps.push('map.save');
  if(selections.ipv6_mode!=null)config.ipv6_mode=selections.ipv6_mode;
  if(typeof callback==='function')await callback();
 };
 const section=Map.prototype.section;
 Map.prototype.section=function(){const s=section.apply(this,arguments);s.addModalOptions=()=>{};return s;};
 Element.prototype.prepend=function(node){this.children.unshift(node);};

 location.pathname='/admin/services/routepilot/cloudflare/routing';
 config.scope='lan';config.ipv6_mode='block';config.backend='masque';
 const routing=new View();await routing.render([null,null,[],directory]);
 selections.ipv6_mode='proxy';
 const before=JSON.stringify(config);
 for(const failure of required){
  failed=failure;steps.length=0;
  assert.equal(await routing.applySettings(),false);
  assert.deepEqual(steps,['ipv6-preflight']);
  assert.equal(JSON.stringify(config),before,'failed '+failure+' does not parse/save/commit a proxy draft');
  assert.match(lastModal.textContent,/条件未通过.*尚未保存/);
 }
 failed='';malformed=true;steps.length=0;
 assert.equal(await routing.applySettings(),false);assert.deepEqual(steps,['ipv6-preflight']);
 assert.equal(JSON.stringify(config),before);
 malformed=false;
 for(const invalid of ['missing','duplicate','unavailable']){
  altered=invalid;steps.length=0;
  assert.equal(await routing.applySettings(),false);assert.deepEqual(steps,['ipv6-preflight']);
  assert.equal(JSON.stringify(config),before);
 }
 altered='';
 rejected=true;steps.length=0;
 assert.equal(await routing.applySettings(),false);assert.doesNotMatch(lastModal.textContent,/PRIVATE_BACKEND_FAILURE/);
 assert.equal(JSON.stringify(config),before);
 rejected=false;steps.length=0;
 assert.ok(await routing.applySettings(),'new draft exit registration may pass despite saved exit check failing');
 assert.deepEqual(steps,['ipv6-preflight','map.save','uci.save']);
 assert.equal(config.ipv6_mode,'proxy');

 // A helper that inspected the saved LAN cannot authorize different draft interfaces.
 selections.lan_interfaces=['br-guest'];steps.length=0;
 const beforeLan=JSON.stringify(config);
 assert.equal(await routing.applySettings(),false);assert.deepEqual(steps,[]);
 assert.equal(JSON.stringify(config),beforeLan);assert.match(lastModal.textContent,/先以 IPv6 阻断模式保存接管接口/);
 selections.ipv6_mode='block';steps.length=0;failed='offload';
 assert.ok(await routing.applySettings(),'block remains saveable while IPv6 prerequisites fail');
 assert.deepEqual(steps,['map.save','uci.save']);

 // Without an effective IPv6 proxy target an unrelated rule edit stays saveable.
 config.scope='devices';config.ipv6_mode='proxy';
 policies.push({'.name':'overridden',enabled:'1',mode:'global',ipv6_mode:'block'});
 location.pathname='/admin/services/routepilot/rules/sources';
 const sources=new View();await sources.render([null,null,[],directory]);steps.length=0;
 assert.ok(await sources.applySettings());assert.deepEqual(steps,['map.save','uci.save']);
 policies.pop();
 // A per-device proxy choice must be checked before the dialog writes its policy.
 config.scope='devices';config.ipv6_mode='block';
 policies.push({'.name':'device',enabled:'1',mode:'global',mac:'02:00:00:00:00:01',ip:'10.1.0.20',ipv6_mode:'block',egress_guard:'0'});
 location.pathname='/admin/services/routepilot/cloudflare/devices';
 const devices=new View();await devices.render([null,null,[{name:'br-lan',up:true,network:'10.1.0.0/24'}],directory]);
 const fields={...policies[0],ipv6_mode:'proxy'};
 const dialog={root:E('div'),async save(){steps.push('device.save');Object.assign(policies[0],fields);}};
 const modal={map:dialog,children:Object.keys(fields).map(option=>({option,formvalue:()=>fields[option]}))};
 devices.map.children[0].addModalOptions(modal,'device');
 steps.length=0;const beforePolicy=JSON.stringify(policies);
 await assert.rejects(()=>dialog.save(),/IPv6 代理条件未通过/);
 assert.deepEqual(steps,['ipv6-preflight']);assert.equal(JSON.stringify(policies),beforePolicy);
 failed='';steps.length=0;await dialog.save();
 assert.deepEqual(steps,['ipv6-preflight','device.save']);assert.equal(policies[0].ipv6_mode,'proxy');
 failed='nat66';steps.length=0;const nonce=config.apply_nonce;
 assert.equal(await devices.applySettings(),false,'Apply rechecks an existing per-device proxy after modal save');
 assert.deepEqual(steps,['ipv6-preflight']);assert.equal(config.apply_nonce,nonce);
 fields.ipv6_mode='block';steps.length=0;await dialog.save();
 assert.deepEqual(steps,['device.save']);assert.equal(policies[0].ipv6_mode,'block');
 const added={enabled:'1',mode:'global',mac:'02:00:00:00:00:02',ipv6_mode:'proxy',egress_guard:'0'};
 const addDialog={root:E('div'),async save(){steps.push('device.add');policies.push({'.name':'new_device',...added});}};
 devices.map.children[0].addModalOptions({map:addDialog,children:Object.keys(added).map(option=>({option,formvalue:()=>added[option]}))},'new_device');
 steps.length=0;await assert.rejects(()=>addDialog.save(),/IPv6 代理条件未通过/);
 assert.deepEqual(steps,['ipv6-preflight']);assert.equal(policies.length,1);
 failed='';steps.length=0;await addDialog.save();
 assert.deepEqual(steps,['ipv6-preflight','device.add']);assert.equal(policies[1].ipv6_mode,'proxy');
 console.log('IPv6 save: prerequisites checked before writes, draft exit allowed, block preserved and device dialogs rechecked');
})().catch(error=>{console.error(error);process.exitCode=1;});
`;
vm.runInNewContext(
  harness + cases,
  { require, __dirname, console, Buffer, TextEncoder, setImmediate, process },
  { filename: __filename }
);
