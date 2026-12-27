// Exercise the released page modules with synthetic LuCI forms and read/write counters.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const harness = fs.readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8')
  .split('(async()=>{')[0]
  .replace('{location,crypto:', '{location,get sessionStorage(){return tabStorage;},crypto:');
const cases = String.raw`
(async () => {
  const store = new globalThis.Map();
  tabStorage = {getItem:k=>store.get(k), setItem:(k,v)=>store.set(k,v), removeItem:k=>store.delete(k)};
  const data = [null,null,[],directory,null,{nodes:[]},null,{}];
  const render = async route => {
    location.pathname='/admin/services/routepilot/'+route;
    const view=new View(); const root=await view.render(data); return {view,root};
  };
  config.enabled='1';config.apply_nonce='saved';
  current={...current,time:Date.now()/1000,applied_nonce:'saved',scope:'devices',ipv6_guard:'blocking'};
  test={...current,state:'done',finished_at:Date.now()/1000,results:['google','youtube','github','taobao','baidu'].map(id=>({id,state:'ok'}))};
  const overview=await render('overview');await tick();
  assert.match(overview.root.textContent,/IPv4 网站检测通过.*IPv6 保持保护性阻断/);
  assert.ok(overview.root.find(el=>el.attrs['data-state']==='partial'));
  config.enabled='0';config.apply_nonce='stop';
  const stopping=await render('overview');await tick();
  assert.equal(stopping.root.querySelector('.rp-status-badge').textContent,'关闭待确认');
  assert.ok(!stopping.root.find(el=>el.attrs['data-state']==='off'));

  config.enabled='1';config.apply_nonce='B';current.applied_nonce='A';
  Map.prototype.save=async function(callback){ if(callback)await callback(); };
  uci.save=async()=>{};
  const routing=await render('cloudflare/routing');await tick();
  assert.match(routing.root.querySelector('.rp-group-state').textContent,/旧配置运行中，新配置待应用/);
  const receipt=await routing.view.applySettings();
  assert.ok(receipt.nonce);
  const baseRead=mockedFS.read.bind(mockedFS);
  mockedFS.read=f=>f.endsWith('/status.json')?Promise.reject(Error('unavailable')):baseRead(f);
  const realNow=Date.now;
  try { Date.now=()=>realNow()+90000; await tick(); } finally { Date.now=realNow; }
  assert.match(lastModal.textContent,/实际应用结果未知/);
  mockedFS.read=baseRead;
  current={...current,applied_nonce:receipt.nonce,time:Date.now()/1000};
  await lastModal.find(el=>el.tag==='button'&&el.textContent==='重新读取实际状态').attrs.click();
  assert.match(lastModal.textContent,/后台已应用本次配置.*IPv6 保持保护性阻断/);
  assert.equal(config.apply_nonce,receipt.nonce);

  config.dns_domestic='192.0.2.53';
  const dns=await render('cloudflare/dns');
  const widget=root=>root.find(el=>el.attrs.id==='cbi-routepilot-main-dns_domestic').find(el=>el.tag==='select');
  selections.dns_domestic='192.0.2.54';widget(dns.root).listeners.input();
  await render('cloudflare/devices');const returned=await render('cloudflare/dns');
  assert.equal(selections.dns_domestic,'192.0.2.54');
  assert.equal(config.dns_domestic,'192.0.2.53');
  assert.match(returned.root.textContent,/放弃 DNS 草稿/);
  const option=lastMap.children.flatMap(s=>s.children).find(f=>f.option==='dns_domestic');
  option.getUIElement=()=>({setValue:v=>{selections.dns_domestic=v;}});
  returned.root.find(el=>el.tag==='button'&&el.textContent==='放弃 DNS 草稿').attrs.click();
  assert.equal(selections.dns_domestic,'192.0.2.53');
  selections.dns_domestic='192.0.2.54';widget(returned.root).listeners.input();
  config.dns_domestic='192.0.2.60';
  await render('cloudflare/dns');assert.equal(selections.dns_domestic,'192.0.2.60','another saved value supersedes an old draft');

  const backup=await render('backup');
  const picker=backup.root.find(el=>el.attrs.type==='file');
  const submit=backup.root.find(el=>el.tag==='button'&&el.textContent==='确认替换设置并关闭接管');
  const cancel=backup.root.find(el=>el.tag==='button'&&el.textContent==='取消导入');
  let writes=0, commits=0, finishOld;
  const file={size:256,text:async()=>JSON.stringify({format:'routepilot-masque-v3',sections:[
    {'.name':'main','.type':'main',scope:'lan',vnet_usa:'legacy',api_token:'EXCLUDED'},{'.name':'phone','.type':'policy',enabled:'1',private_key:'EXCLUDED'}]})};
  const choose=f=>picker.attrs.change({target:{files:[f]}});
  let sent;
  mockedFS.write=async(path,text)=>{writes++;sent=JSON.parse(text).payload;};
  const baseExec=mockedFS.exec.bind(mockedFS);
  mockedFS.exec=async (prog,args)=>{
    if(args[0]==='settings-schema')return {code:0,stdout:JSON.stringify({enums:{main:{scope:['lan','devices']},policy:{}},lists:[],base_revision:'preview'})};
    if(args[0]!=='settings-import')return baseExec(prog,args);
    commits++;return {code:0,stdout:JSON.stringify({imported:true,request_id:args[1].split(':')[0]})};
  };
  uci.load=uci.unload=async()=>{};
  const pending=choose({size:128,text:()=>new Promise(resolve=>{finishOld=resolve;})});
  cancel.attrs.click();finishOld(await file.text());await pending;
  assert.equal(submit.disabled,true);assert.equal(writes,0);
  await choose(file);assert.equal(submit.disabled,false);
  assert.match(backup.root.textContent,/设备策略 1 条，其中原启用 1 条/);
  assert.match(backup.root.textContent,/已排除不支持的配置字段 × 2/);
  cancel.attrs.click();assert.equal(writes,0);assert.equal(commits,0);
  await choose(file);await Promise.all([submit.attrs.click(),submit.attrs.click()]);
  assert.equal(writes,1);assert.equal(commits,1);assert.equal(submit.disabled,true);
  assert.equal(sent.sections[0].vnet_usa,'legacy');
  assert.doesNotMatch(JSON.stringify(sent),/EXCLUDED/);
  console.log('Confirmed IPv6 degradation, close acknowledgment, stale revisions, apply recheck, DNS drafts and cancel/confirm import.');
})().catch(error=>{console.error(error);process.exitCode=1;});
`;
vm.runInNewContext('let tabStorage;\n'+harness+cases,
  {require,__dirname,console,Buffer,TextEncoder,Date,setImmediate,process},{filename:__filename});
