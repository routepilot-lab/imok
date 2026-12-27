'use strict';
// Only synthetic values enter this adapter. No HTTP/RPC calls are made by fs/uci.
const routes=[['overview','总览'],['runtime','WARP 安装与更新'],['cloudflare/account','账户'],['cloudflare/endpoint','入口'],['cloudflare/routing','分流'],['cloudflare/devices','设备'],['cloudflare/dns','DNS'],['cloudflare/workers','Workers'],['rules/overview','更新'],['rules/sources','来源'],['rules/manage','规则'],['rules/custom','自定义'],['clients','客户端接入'],['backup','迁移']];
let portableClients=[];
function previewScope(){
  const lan=document.getElementById('widget-scope')?.value==='lan';
  for(const [id,hide] of [['lan_mode',!lan],['_device_mode',lan]]) {
    const field=document.getElementById('cbi-routepilot-main-'+id);
    if(field) field.classList.toggle('cbi-value-hidden',hide);
  }
}
document.addEventListener('change',e=>{if(e.target.id==='widget-scope')previewScope();});
const savedServiceTeams=new Set();
const params=new URLSearchParams(location.search),base='/cgi-bin/luci/admin/services/routepilot';let bundle,mode=params.get('scenario')||'running',tick,config,status,test,view,serial=0,formValues={},writes=[];
window.previewAudit={writes,calls:[],requests:[],interval:2,adapter:'synthetic form adapter'};window.addEventListener('unhandledrejection',e=>{window.previewError=String(e.reason);});
function E(tag,attrs,children){const el=document.createElement(tag);for(const[k,v]of Object.entries(attrs||{})){if(typeof v==='function')el.addEventListener(k,v);else if(v!=null&&v!==false)el.setAttribute(k,v);}// Match target LuCI dom.append: array entries are stringified, including null.
const items=Array.isArray(children)?children:children==null?[]:[children];for(const c of items)el.append(c instanceof Node?c:document.createTextNode(String(c)));return el;}
class Base{}Base.extend=function(props){class Module extends this{}Object.assign(Module.prototype,props);return Module;};
const samplePolicy={'.name':'demo',enabled:'1',name:'示例办公设备',mac:'02:00:00:00:00:01',ip:'192.168.50.10',mode:'bypass_cn',ipv6_mode:'block'};
class FormMap{
 constructor(){this.children=[];this.data={save(){throw Error('Unexpected native session staging');}};}
 section(type,id,_kind,title){const section={children:[],option(type,name,label,help){const option={option:name,title:label,value(k,v){(this.keylist??=[]).push(k);(this.vallist??=[]).push(v);},depends(){},retain:true,formvalue(){return document.getElementById('widget-'+name)?.value??formValues[name]??config[name];},getUIElement(){return{setValue(v){const el=document.getElementById('widget-'+name);if(el)el.value=v;formValues[name]=v;}};},triggerValidation(){},renderWidget(_id,_index,value){if(type==='DummyValue'&&!this.onclick)return E('span',{},value||'');if(this.onclick)return E('button',{class:'btn',click:()=>this.onclick()},this.inputtitle||label);let el;if(type==='Flag')el=E('input',{type:'checkbox',checked:value==='1'});else if(this.keylist){el=E('select',{class:'cbi-input-select'},this.keylist.map((k,i)=>E('option',{value:k},this.vallist[i])));el.value=value||this.keylist[0]||'';}else el=E('input',{class:'cbi-input-text',type:'text',value:value||''});el.id='widget-'+name;el.addEventListener('input',()=>formValues[name]=el.value);return el;}};this.children.push(option);option.help=help;return option;},render(){if(type==='GridSection'){const sample=samplePolicy;return Promise.all(this.children.map(o=>Promise.resolve(o.renderWidget('main',0,sample[o.option])).then(control=>E('td',{id:'cbi-routepilot-main-'+o.option,class:'td cbi-value-field','data-title':o.title},control)))).then(cells=>E('section',{class:'cbi-section'},[E('p',{class:'rp-help'},'模拟设备行；原生 LuCI 的新增、删除、排序及校验需在测试固件中复核。'),...(title?[E('p',{class:'rp-help'},title)]:[]),E('table',{class:'table cbi-section-table'},[E('tr',{class:'tr table-titles'},this.children.map(o=>E('th',{class:'th'},o.title))),E('tr',{class:'tr cbi-section-table-row'},cells)])]));}return Promise.all(this.children.map(o=>Promise.resolve(o.renderWidget('main',0,o.cfgvalue?o.cfgvalue():config[o.option])).then(control=>E('div',{id:'cbi-routepilot-main-'+o.option,class:'cbi-value'},[E('label',{class:'cbi-value-title'},o.title),E('div',{class:'cbi-value-field'},[control,...(o.help?[E('p',{class:'cbi-value-description'},o.help)]:[])])])))).then(nodes=>E('section',{class:'cbi-section'},[...(title?[E('h3',{},title)]:[]),E('div',{class:'cbi-section-node'},nodes)]));}};this.children.push(section);return section;}
 renderContents(){return Promise.all(this.children.map(s=>s.render())).then(nodes=>E('div',{class:'cbi-map'},nodes));}
 render(){return this.renderContents();}save(callback){const fields=[];
for (const section of this.children) for (const {option} of section.children) {
 const input=document.getElementById('widget-'+option);
 if(!input||input.disabled||!(option in formValues))continue;
 const val=input.type==='checkbox'?(input.checked?'1':'0'):input.value;
 if(input.closest('.cbi-section-table-row'))samplePolicy[option]=val;
 else config[option]=val;
 fields.push(option);
}
writes.push({action:'form.save',fields});if(typeof callback==='function')callback();return this.data.save();}
}
function traffic(){if(['empty','network'].includes(mode))return null;const now=Date.now()/1000,today=new Date().toISOString().slice(0,10),days={};for(let i=0;i<7;i++){if(i===4)continue;const day=new Date(Date.now()-i*86400000).toISOString().slice(0,10);days[day]={bytes:{proxy_up:1200000*(7-i),proxy_down:95000000*(7-i),direct_up:1500000*(7-i),direct_down:220000000*(7-i)}};}return{schema:1,state:'observing',time:now-(mode==='stale'?120:0),today,days,total:{proxy_up:90000000,proxy_down:7800000000,direct_up:70000000,direct_down:15800000000},history:[{rate:{proxy_up:10240,proxy_down:1572864,direct_up:20480,direct_down:81920}}],offload:'enabled',started_at:now-172800,timezone:'KST +0900',clock_synced:true,gaps:1,client_version:'预览示例版本'};}
function dnsFixture(){return{schema:1,state:'running',time:Date.now()/1000,runtime_id:'preview',generation:'rules',process_instance:'preview-dns',control_available:true,upstreams:{dns_domestic:'223.5.5.5',dns_foreign:'1.1.1.1',transport:'tcp'},policies:[{index:0,cache_entries:24,cache_hits:72,requests:100,errors:0}]};}
const usaId='00000000-0000-4000-8000-000000000111';
const compareDemo=params.get('demo')==='routes' && location.pathname.endsWith('/routing') && mode==='running';
function routeExamples() {
  const names=['云端出口 · 美国西部','首尔办公室','Cloud Connect · 洛杉矶','新加坡 · 备用线路','账户默认网络'];
  return names.map((name,i)=>({id:(i===4?previewExits[2]:i<2?previewExits[i]:null)?.id||('00000000-0000-4000-8000-00000000000'+i),name,is_default:i===4}));
}
const demoTime=Math.floor(Date.now()/1000)-85;
function comparisonDemo(){
  const targets=routeExamples().slice(0,4).map(n=>n.id);
  return {id:'demo',kind:'exit',state:'done',targets,finished_at:demoTime,rows:targets.map((target,i)=>
    i===3?{target,state:'error',message:'目标隧道连接失败'}:
      {target,state:'done',measurement_version:2,https_connect_median_ms:[218,127,239][i],
       stable_mbps:[56.4,78.2,41.8][i],average_mbps:[54,74,38][i],region:['US','KR','US'][i],
       exit_ip:'192.0.2.'+(i+1),cpu_busy_percent:13,cpu_busiest_core_percent:18,measured_at:demoTime-i*12})};
}
const directory=()=>({available:!['empty','login','runtime-missing','runtime-ready','runtime-download-failed'].includes(mode),read_at:Date.now(),last_success_at:Date.now(),networks:compareDemo?routeExamples():[{id:usaId,name:'示例美国出口'},{id:'00000000-0000-4000-8000-000000000222',name:'示例首尔出口'},{id:'00000000-0000-4000-8000-000000000333',name:'示例默认网络',is_default:true}]});
function fixtures(){const now=Date.now()/1000;const needsRuntime=['runtime-missing','runtime-ready','runtime-download-failed','runtime-installing'].includes(mode);config={enabled:needsRuntime||['off','login'].includes(mode)?'0':'1',scope:mode==='edit-device'?'devices':'lan',organization:needsRuntime?'':'example-team',exit:needsRuntime||mode==='login'?'':'usa',vnet_usa:usaId,lan_interfaces:['br-lan'],lan_mode:'bypass_cn',ipv6_mode:mode==='ipv6-direct'?'direct':mode==='ipv6-proxy'?'proxy':'block',dns_domestic:'223.5.5.5',dns_foreign:'1.1.1.1',dns_transport:'tcp',dns_cache:'1',apply_nonce:'preview-1',update_hours:'168',china_url:'https://example.com/china.txt',china_domains_url:'https://example.com/china_domains.txt',gfw_url:'https://example.com/gfw.txt',whitelist_url:'https://example.com/whitelist.txt'};status={supervisor_version:mode==='legacy'?undefined:mode==='older'?'4.0.0-6':bundle.version.package,state:needsRuntime||mode==='off'?'disabled':mode==='error'?'error':['pending','login'].includes(mode)?'preparing':'running',time:now-(mode==='stale'?120:0),exit:'usa',exit_ip:'192.0.2.1',protocol:mode==='worker'?'Workers':'MASQUE',backend:mode==='worker'?'worker':'masque',endpoint_summary:{address:mode==='smart'?'162.159.197.2:443':'',smart:mode==='smart'},backup_name:'示例备用',scope:'lan',devices:[{ip:'192.168.50.0/24',mode:'bypass_cn'}],runtime_id:'preview',generation:'rules',applied_nonce:mode==='pending'?'older':'preview-1',message:mode==='error'?'模拟连接失败，真实服务未受影响':'模拟运行状态'};test={...status,state:'done',started_at:now-4,finished_at:now-2,results:['google','youtube','github','taobao','baidu'].map((id,i)=>({id,state:mode==='webfail'&&i===0?'failed':'ok',message:'模拟检测结果',ms:120+i*40}))};}
const ui=window.previewUI={uploadFile(){writes.push({action:'simulated runtime upload'});return Promise.resolve({size:1024});},addNotification(_,node){document.querySelector('#app').prepend(E('div',{role:'alert',class:'rp-help'},node));},hideModal(){const dlg=document.querySelector('dialog');if((location.pathname.endsWith('/clients')||location.pathname.endsWith('/runtime'))){document.body.classList.remove('modal-overlay-active');if(dlg?.open)dlg.close();}else{dlg?.close();dlg?.remove();}},showModal(title,children,...classes){this.hideModal();let dlg=document.querySelector('dialog');if((location.pathname.endsWith('/clients')||location.pathname.endsWith('/runtime'))){if(!dlg){dlg=E('dialog');document.body.append(dlg);dlg.addEventListener('cancel',event=>{event.preventDefault();dlg.querySelector('.right > button, .right > .btn, .button-row > .btn')?.click();});}dlg.className='modal';dlg.classList.add(...classes);dlg.replaceChildren(E('h4',{},title),...children);document.body.classList.add('modal-overlay-active');dlg.showModal();return dlg;}dlg=E('dialog',{class:['modal',...classes].join(' ')},[E('h4',{},title),...children]);document.body.append(dlg);dlg.showModal();return dlg;},menu:{load(){return Promise.resolve({});},flushCache(){}}};
const previewExits=[{id:'00000000-0000-4000-8000-000000000111',name:'阿里云美国',is_default:false},{id:'00000000-0000-4000-8000-000000000222',name:'阿里云首尔',is_default:false},{id:'00000000-0000-4000-8000-000000000333',name:'默认',is_default:true}];
function previewNetwork(selected=previewExits[0].id){return {state:'confirmed',selected_id:selected,selected_name:previewExits.find(n=>n.id===selected).name,networks:previewExits,checked_at:Date.now()/1000-60};}
function portableFixture(){const now=Date.now()/1000,cfg={endpoint:'162.159.197.2',port:443,dns:'162.159.36.1',mtu:1280,keepalive:30,cc:'cubic'};portableClients=mode==='empty'?[]:[{id:'1'.repeat(32),name:'我的 iPhone',organization:'example-team',settings:{...cfg},state:mode==='error'?'review':'registered',label:mode==='error'?'配置待核对':'注册信息已核验',ipv4:'100.96.0.88',ipv6:'2606:4700:cf1:1000::88',has_registration:true,exportable:!['error','default-exit'].includes(mode),busy:false,tunnel_verified:false,exit_verified:false,network:previewNetwork(mode==='default-exit'?previewExits[2].id:previewExits[0].id),subscription:{state:mode==='subscription'?'published':'none',enabled:mode==='subscription',needs_update:false,synced_at:mode==='subscription'?now-60:0},fingerprint:'a'.repeat(64),last_checked_at:now-60,error:mode==='error'?'模拟：云端配置尚未匹配，不能导出':null},{id:'2'.repeat(32),name:'备用平板',organization:'example-team',settings:{...cfg},state:'draft',label:'尚未注册',has_registration:false,exportable:false,busy:false}];}
function portableExec(path,args){window.previewAudit.requests.push(path);if(args[0]==='prepare')return Promise.resolve({code:0,stdout:'{"ready":true}'});if(path.endsWith('-list')){if(mode==='network')return Promise.reject(Error('模拟：客户端列表读取中断'));return Promise.resolve({code:0,stdout:mode==='malformed'?'{':JSON.stringify({schema:1,team:mode==='unconfigured-team'?{name:'',error:'请先在「账户与协议」保存本机的 Cloudflare 团队名称'}:{name:config.organization,error:''},clients:portableClients.map(row=>({...row,service_auth_saved:savedServiceTeams.has(row.organization)})),capabilities:{shadowrocket:true,vnet:true,private_subscription:true,service_token:true,wireguard:true}})});}const action=args[0],pending=mockedFS.pending||{},payload=pending.payload||{},row=portableClients.find(x=>x.id===payload.id);writes.push({action:'client-'+action});let result={request_id:pending.request_id};if(mode==='permission')return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟权限不足；没有调用后端'})});if(action==='create'){const protocol=payload.protocol||'masque',wg=protocol==='wireguard';const client={id:crypto.randomUUID().replaceAll('-',''),name:payload.name,organization:config.organization,protocol,settings:{endpoint:wg?'162.159.193.2':'162.159.197.2',port:wg?2408:443,dns:'162.159.36.1',mtu:1280,keepalive:wg?25:30,cc:'cubic'},state:'draft',label:'尚未注册',busy:false,has_registration:false,exportable:false};portableClients.push(client);result.client=client;}else if(action==='edit'){row.settings={...payload.settings,port:Number(payload.settings.port),mtu:Number(payload.settings.mtu),keepalive:Number(payload.settings.keepalive)};if(row.subscription?.enabled)row.subscription.needs_update=true;result.client=row;}else if(action==='select_exit'){if(!previewExits.some(n=>n.id===payload.vnet_id&&!n.is_default)||payload.expected_vnet_id!==row.network.selected_id)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：云端选择已变化或目标不可选'})});row.network=previewNetwork(payload.vnet_id);row.exportable=true;row.network_selection_verified=true;result.queued=true;}else if(action==='publish_subscription'){if(payload.confirm!==true||!row.exportable)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：请先选择出口并确认私密订阅'})});row.subscription={state:'published',enabled:true,needs_update:false,synced_at:Date.now()/1000};result.queued=true;}else if(action==='subscription_link'){result.uri='https://subscription.example.invalid/s/SIMULATED-NOT-A-TOKEN';}else if(action==='stop_subscription'){if(payload.confirm!==row.name)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：名称不匹配'})});row.subscription={state:'disabled',enabled:false,needs_update:false,synced_at:Date.now()/1000};result.queued=true;}else if(action==='export'){const port=payload.trial_port||row.settings.port;result.uri=row.protocol==='wireguard'?['[Interface]','PrivateKey = SIMULATED-NOT-A-KEY','Address = '+row.ipv4+'/32','DNS = '+row.settings.dns,'MTU = 1280','','[Peer]','PublicKey = SIMULATED-NOT-A-KEY','AllowedIPs = 0.0.0.0/0','Endpoint = '+row.settings.endpoint+':'+port,'PersistentKeepalive = 25','Reserved = 1,2,3'].join('\n'):'masque://162.159.197.2:'+port+'?publicKey=SIMULATED-NOT-A-KEY&privateKey=SIMULATED-NOT-A-KEY&ip='+row.ipv4+'&dns='+row.settings.dns+'&mtu=1280&sni=zt-masque.cloudflareclient.com&udp=1&cc=cubic&keepalive=30#SIMULATED';result.exit_verified=false;}else if(action==='delete'){if(!row||payload.confirm!==row.name||row.busy||row.state==='unknown'||row.subscription?.enabled)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：不允许删除'})});if(row.has_registration&&row.state!=='revoked')return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：请先撤销云端注册'})});portableClients=portableClients.filter(x=>x!==row);result.deleted=true;}else if(action==='forget_service_auth'){savedServiceTeams.delete(row.organization);result.forgotten=true;}else if(action==='register'){if(!payload.accept_terms)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：请确认条款'})});if(payload.remember_service_auth===true)savedServiceTeams.add(row.organization);Object.assign(row,{state:'registered',label:'模拟注册完成',ipv4:'100.96.0.99',has_registration:true,exportable:false,network:previewNetwork(previewExits[2].id)});result.queued=true;}else if(action==='revoke'){if(payload.confirm!==row.name)return Promise.resolve({code:1,stdout:JSON.stringify({error:'模拟：名称不匹配'})});Object.assign(row,{state:'revoked',label:'模拟：云端注册已撤销',exportable:false});result.queued=true;}else if(action==='refresh'){row.last_checked_at=Date.now()/1000;result.queued=true;}return Promise.resolve({code:0,stdout:JSON.stringify(result)});}

let runtimeHours=24,runtimeJob={},runtimeOnline=null,runtimeInstalled=false,runtimePlan='';
function runtimeFixture(){const missing=!runtimeInstalled&&['runtime-missing','runtime-ready','runtime-download-failed','runtime-installing'].includes(mode),failed=mode==='runtime-offline',update=mode==='runtime-update';return {schema:1,supported:mode!=='runtime-unsupported',installed:!missing,runtime_exists:!missing,registration_files_present:missing?null:!runtimeInstalled&&mode!=='login',local_version:missing?null:'2026.8.2115.0',latest_version:failed||missing?null:update?'2026.9.1.0':'2026.8.2115.0',update_available:update,check:{state:mode==='runtime-checking'?'checking':failed?'failed':missing?'idle':'checked',checked_at:missing?0:1794268800,last_attempt_at:1794268800,message:failed?'模拟官方源网络不可用；未修改现有环境':''},settings:{hours:runtimeHours},job:mode==='runtime-installing'?{state:'running',phase:'download_base',bytes_done:1024,bytes_total:4096}:runtimeJob,backups:missing?[]:[{id:'c'.repeat(32),version:'2026.7.1.0',created_at:1794268800}],recovery_required:mode==='runtime-recovery',next_check_at:runtimeHours?1794268800+runtimeHours*3600:0,automatic_install:false,environment:{architecture:'aarch64',system:'OpenWrt 24.10 · 模拟',free_bytes:8*1073741824,available_memory:512*1048576,can_prepare:mode!=='runtime-unsupported',issues:mode==='runtime-unsupported'?['模拟：不支持此架构']:[]},online:runtimeOnline||(mode==='runtime-ready'?{state:'ready',version:'2026.8.2115.0',message:'模拟文件已准备，未下载或安装'}:mode==='runtime-download-failed'?{state:'failed',message:'模拟官方软件源暂时不可达；未安装'}:{state:'idle'})};}
function runtimeExec(args){const action=args[0],request=JSON.parse(mockedFS.pendingRaw||'{}'),payload=request.payload||{};let result={request_id:request.request_id};if(action==='prepare')result={ready:true};else if(action==='settings')runtimeHours=payload.hours;else if(action==='plan'){runtimePlan=payload.operation;result.plan={id:'d'.repeat(32),version:payload.operation==='upgrade'?'2026.9.1.0':payload.operation==='online-install'?'2026.8.2115.0':null,operation:payload.operation};}else if(action==='prepare-online'){runtimeOnline={state:'ready',version:'2026.8.2115.0',message:'模拟文件已准备，未下载或安装'};runtimeJob={state:'success',message:'模拟文件已准备；请确认安装。未访问官方源或真实路由器'};}else if(action==='first-install'&&payload.confirmation==='CONFIRM'){
 result.submitted=true;
 runtimeJob={state:'running',phase:'download_base',bytes_done:8*1048576,bytes_total:28*1048576,message:'模拟下载 Debian 基础环境'};
 setTimeout(()=>{runtimeJob={state:'running',phase:'verify_install',message:'模拟运行环境自检'};},3000);
 setTimeout(()=>{
  runtimeInstalled=true;
  runtimeOnline={state:'installed',version:'2026.8.2115.0'};
  runtimeJob={state:'success',phase:'installed',message:'模拟安装自检通过'};
 },5500);
}else if(action==='check')runtimeJob={state:'success',message:'模拟版本检查完成；未访问官方源或真实路由器'};else if(action==='execute'){runtimeJob={state:'success',message:'模拟维护流程已确认；未执行真实安装、升级或回滚'};if(runtimePlan==='online-install'){runtimeInstalled=true;runtimeOnline={state:'installed',version:'2026.8.2115.0'};}}return Promise.resolve({code:0,stdout:JSON.stringify(result)});}

const fixtureAddress='162.159.197.2:443', formerAddress='162.159.197.1:443';
const measuredAt=Date.now()/1000;
let endpointSaved=null, coordMode='shadow', coordRevision='';
function endpointSubmit(action,request) {
  const revision=request.request_id;
  if(action==='endpoint-save')endpointSaved={hours:endpointFixture().settings.hours,...request.payload,revision,staged:false};
  else endpointSaved={...endpointFixture().settings,hours:request.payload.hours};
  window.previewAudit.endpointInput=request.payload;
  return {saved:true,request_id:revision,settings:endpointSaved,preference_tag:'after-save'};
}
function probeRow(address,median_ms) {
  return {address,attempts:3,failed:0,median_ms};
}
function probeContext() {
  return {runtime_id:'preview',endpoint_generation:'',candidate_entries:[fixtureAddress]};
}
function manualFixture() {
  if(!mode.startsWith('scores-'))return null;
  const test=mode.slice(7);
  const context=probeContext();
  let address=fixtureAddress;
  if(test==='other-line')context.runtime_id='previous';
  if(test==='other-entry')context.endpoint_generation='previous';
  if(test==='changed-list'||test==='yesterday')context.candidate_entries=[address=formerAddress];
  if(test==='legacy')delete context.runtime_id;
  const age=['expired','yesterday'].includes(test)?86400:test==='auto-newer'?60:5;
  return {...context,state:'done',transport:'tls_tcp',finished_at:measuredAt-age,
    rows:[probeRow(address,99)],recommended:address};
}
function endpointFixture() {
  const smart=mode.startsWith('quality-')||mode.startsWith('scores-');
  const staged=mode.startsWith('staged');
  const fixed=mode==='staged-preserve-fixed';
  const settings=endpointSaved||{mode:mode==='staged-manual'?'manual':mode.startsWith('staged-preserve')?'preserve':'auto',
    address:mode==='staged-manual'?fixtureAddress:'',hours:24,revision:smart?'revision':'',recovery:smart,
    staged,staged_recovery:mode==='staged'};
  const survey=smart?{...probeContext(),state:'ready',revision:settings.revision,checked_at:measuredAt-30,
    transport:mode.startsWith('quality-')?mode.slice(8):'tls',ranked:[probeRow(fixtureAddress,20)]}:null;
  if(mode==='quality-failed')Object.assign(survey,{state:'unavailable',transport:'tls',ranked:[],rows:[{...probeRow(fixtureAddress,null),failed:3}]});
  if(mode==='quality-busy')Object.assign(survey,{state:'busy',ranked:[]});
  if(mode==='scores-expired')survey.checked_at=measuredAt-7200;
  if(mode==='scores-auto-old-line')survey.runtime_id='previous';
  if(mode.startsWith('cancel-'))return {settings:{...settings,mode:'manual',address:fixtureAddress,revision:'one'},pending:false,
    application:{state:'rejected',phase:'cancelled',revision:'one',connected:false,settings_restored:mode==='cancel-restored'},
    candidates:{entries:[]},collection:{},override_observed:true,configured_override:formerAddress,capability:{supported:true}};
  if(['unknown-fixed','empty-fixed','other-fixed'].includes(mode))Object.assign(settings,{mode:'manual',address:fixtureAddress});
  return {settings,preference_tag:endpointSaved?'after-save':'preview-tag',override_observed:fixed||mode==='other-fixed'||mode==='empty-fixed'||mode==='staged-preserve-empty',configured_override:fixed?fixtureAddress:mode==='other-fixed'?formerAddress:'',
    coordination:{mode:coordMode,events:[{at:measuredAt,action:'healthy',mode:coordMode}]},automatic:survey,application:{},candidates:{entries:smart||fixed?[fixtureAddress]:[]},collection:{},capability:{supported:true},
    recovery_block:{startup_pause:mode==='recovery',new_request_block:mode==='recovery'},
    recovery_offer:mode==='recovery'?{available:true,revision:'preview-revision',context:'preview-context'}:null};
}
const mockedFS={read(p){window.previewAudit.requests.push(p);if(mode==='network')return Promise.reject(Error('模拟网络中断'));if(mode==='malformed')return Promise.resolve('{');let data=compareDemo&&p.endsWith('/speed-compare.json')?comparisonDemo():p.endsWith('version.json')?{package:bundle.version.package}:p.endsWith('/endpoint-quality.json')?manualFixture():p.endsWith('/status.json')?mode==='empty'?null:{...status,time:Date.now()/1000-(mode==='stale'?120:0)}:p.endsWith('/traffic.json')?traffic():p.endsWith('/connectivity.json')?test:p.endsWith('/dns-state.json')?mode==='empty'?null:dnsFixture():p.endsWith('/dns-tests.json')?{...status,state:'done',process_instance:'preview-dns',started_at:Date.now()/1000-5,finished_at:Date.now()/1000-2,results:['domestic','proxy'].flatMap(target=>['udp','tcp'].map(protocol=>({policy:0,target,protocol,domain:'example.com',label:'模拟 LAN',configured_route:target,upstream:target==='domestic'?'223.5.5.5':'1.1.1.1',state:'ok',message:'模拟解析通过',addresses:['192.0.2.2'],ms:32})))}:p.endsWith('/connection-events.json')?{events:[{state:status.state,time:Date.now()/1000-60,fallback:mode==='error'?'direct':null}]}:null;return Promise.resolve(JSON.stringify(data));},write(p,text){this.pendingRaw=text;writes.push({action:'fs.write',path:p});this.pending=JSON.parse(text);return Promise.resolve();},exec(p,args=[]){window.previewAudit.calls.push({path:p,action:args[0]||null});if(p==='/usr/libexec/routepilot-runtime-status')return Promise.resolve({code:0,stdout:JSON.stringify(runtimeFixture())});if(p==='/usr/libexec/routepilot-runtime')return runtimeExec(args);if(p==='/usr/libexec/routepilot-device-usage'){window.previewAudit.requests.push(p);const devices=[{mac:'02:00:00:00:00:51',name:'模拟台式机',upload:67108864,download:1073741824,total:1140850688},{mac:'02:00:00:00:00:52',name:'模拟手机',upload:1048576,download:8388608,total:9437184}];return Promise.resolve({code:0,stdout:JSON.stringify(mode==='usage-unsupported'?{state:'unsupported',devices:[]}:mode==='usage-error'?{state:'error',devices:[]}:{state:'ready',devices:mode==='empty'?[]:devices})});}if(p.startsWith('/usr/libexec/routepilot-clients'))return portableExec(p,args);const action=args[0];if(action==='test'){const now=Date.now()/1000;test={...test,started_at:now-1,finished_at:now,time:now};return Promise.resolve({code:0,stdout:''});}if(action==='guard-preflight')return Promise.resolve(mode==='permission'?{code:1,stderr:'模拟权限不足'}:{code:0,stdout:'模拟流量卸载检查通过'});if(p.endsWith('routepilot-exits'))return Promise.resolve({code:0,stdout:JSON.stringify(directory())});if(p.endsWith('routepilot-backup-list'))return Promise.resolve({code:0,stdout:'{"nodes":[]}'});if(action==='login')return Promise.resolve({code:0,stdout:'https://example.invalid/auth/preview'});if(action==='exit-observe')return Promise.resolve({code:0,stdout:JSON.stringify({...status,state:'done',time:Date.now()/1000,ip:'192.0.2.1',country:'US'})});if(action==='endpoint-info'&&mode==='read-failure')return Promise.resolve({code:1,stderr:'模拟读取失败'});
if(mode.startsWith('receipt-')){
 if(action==='endpoint-save'&&!endpointSaved){
  if(mode==='receipt-refused')return Promise.resolve({code:1,stderr:'模拟拒绝写入'});
  endpointSubmit(action,this.pending);
  if(mode==='receipt-foreign')endpointSaved.revision='other';
  if(mode==='receipt-mismatch')endpointSaved.mode='auto';
  if(mode==='receipt-delay')return new Promise((_,reject)=>{window.completeSave=()=>reject(Error('模拟丢失'))});
  return Promise.reject(Error('模拟丢失'));
 }
 if(action==='endpoint-info'&&endpointSaved){
  if(mode==='receipt-offline'&&!window.readAgain)return Promise.reject(Error('模拟读取中断'));
  return Promise.resolve({code:0,stdout:JSON.stringify({...endpointFixture(),pending:true})});
 }
}
if(action==='endpoint-info'&&endpointSaved&&mode==='saved-offline')return Promise.resolve({code:1,stderr:'模拟读取失败'});
if(action==='endpoint-info'&&mode==='slow-first'&&!window.completeFirst){
 const initial=endpointFixture();
 return new Promise(resolve=>{window.completeFirst=()=>resolve({code:0,stdout:JSON.stringify(initial)})});
}if(action==='endpoint-refresh'&&mode==='other-fixed')return Promise.resolve({code:1,stderr:'模拟刷新失败'});
if(action==='endpoint-save'&&mode==='slow-save'&&!endpointSaved){
 const response=endpointSubmit(action,this.pending);
 return new Promise(resolve=>{window.completeSave=()=>resolve({code:0,stdout:JSON.stringify(response)})});
}if(action==='settings-write'){
 const {owner,edits}=this.pending.payload;
 writes.push({action:'settings-write',edits});
 if(mode==='permission')return Promise.resolve({code:1,stderr:'模拟权限不足'});
 if(mode!=='pending')status.applied_nonce=owner;
 if(mode==='lost-reply')return Promise.resolve({code:1,stderr:'模拟响应丢失'});
 return Promise.resolve({code:0,stdout:JSON.stringify({request_id:this.pending.request_id,nonce:owner,saved:true})});
}if(action==='warp-org-save')return Promise.resolve({code:0,stdout:JSON.stringify({request_id:this.pending?.request_id,organization:this.pending?.payload?.organization,nonce:'preview-org'})});if(['enable','disable'].includes(action)){writes.push({action});if(mode==='permission')return Promise.resolve({code:1,stderr:'模拟权限不足'});config.enabled=action==='enable'?'1':'0';status={...status,state:action==='enable'?'running':'disabled',applied_nonce:'preview-switch'};return Promise.resolve({code:0,stdout:JSON.stringify({enabled:action==='enable',nonce:'preview-switch'})});}const rev='a'.repeat(64);let data=action==='dns-clear'?{...dnsFixture(),ok:true,removed:24}:action==='dns-test'?{state:'submitted',request_id:'preview-dns-job',message:'模拟检测请求已提交；未发送真实 DNS 查询'}:action==='interfaces'?[{name:'br-lan',network:'192.168.50.0/24',up:true}]:action==='rules-info'?{current:{revision:rev,counts:{china:1,china_domains:1,gfw:1,whitelist:1},time:Date.now()/1000-86400,sources:Object.fromEntries(['china','china_domains','gfw','whitelist'].map(k=>[k,'https://example.com/'+k+'.txt'])),hashes:{china:'b'.repeat(64),gfw:'c'.repeat(64)},changes:{china:{added:12,removed:2},gfw:{added:8,removed:1}}},effective:{revision:rev},overrides:{revision:rev,total:0,counts:{}},schedule:{hours:168,state:'scheduled',last_attempt_at:Date.now()/1000-86400,last_success_at:Date.now()/1000-86400,next_due_at:Date.now()/1000+6*86400},application:{state:'applied'},previous:{revision:'d'.repeat(64)},candidate:mode==='candidate'?{revision:'e'.repeat(64),expires_at:Date.now()/1000+3600,declines:{china:{before:100,after:5}}}:null,source_presets:[{id:'example-source',label:'模拟预设来源',kinds:['china','china_domains','gfw','whitelist'],url:'https://example.com/rules.txt'}]}:action==='rules-query'?{...this.pending?.payload,request_id:this.pending?.request_id,entries:this.pending?.payload?.search?['search.example.com']:this.pending?.payload?.kind==='china'?['203.0.113.0/24','198.51.100.0/24']:['example.com','personal.example.com','service.example.com'],origins:{'personal.example.com':'personal'},total:this.pending?.payload?.search?1:this.pending?.payload?.kind==='china'?2:3,page:this.pending?.payload?.page||1,pages:1}:action==='route-explain'?{request_id:this.pending.request_id,mode:'bypass_cn',dns:'domestic',path:'direct',reasons:['direct_set','proxy_set'],current:true,ipv6:'block',conflicts:1}:
['settings-begin','settings-prepare','settings-commit-check','settings-finish'].includes(action)?{request_id:args[1].split(':')[0]}:
action==='settings-result'?{request_id:args[1].split(':')[0],nonce:status.applied_nonce,saved:status.applied_nonce===args[1].split(':')[0]}:
action==='settings-check'?{valid:true,request_id:this.pending.request_id}:
action==='personal-export'?{revision:'sample',rules:Object.fromEntries(['china','china_domains','gfw','whitelist'].map(k=>[k,{added:k==='gfw'?['sample.net']:[],excluded:[]}]))}:
action==='settings-schema'?{enums:{main:{scope:['devices','lan'],lan_mode:['global','direct','whitelist','gfw','bypass_cn']},policy:{}},base_revision:'base',personal_revision:'sample',lists:[]}:
action==='coordinator-status'?{mode:coordMode,revision:coordRevision,confirmed:true,events:[{at:Date.now()/1000,action:'healthy',mode:coordMode}]}:
action==='coordinator-mode'?{request_id:(coordRevision=this.pending.request_id),mode:(coordMode=this.pending.payload.mode)}:
action==='endpoint-info'?endpointFixture():['endpoint-schedule','endpoint-save'].includes(action)?endpointSubmit(action,this.pending):action==='warp-info'?{state:'available',protocol:'MASQUE',source:'local',message:'模拟客户端设置，未连接真实设备'}:{};return Promise.resolve({code:0,stdout:JSON.stringify(data)});}};
async function render(){const generation=++serial;fixtures();portableFixture();formValues={};tick=null;const uci={load(){return Promise.resolve();},get(c,s,k){return k==null?{...config}:config[k];},sections(c,t){return t==='policy'?[{...samplePolicy}]:[];},set(c,s,k,v){config[k]=v;},save(){writes.push({action:'uci.save'});return Promise.resolve();}};const Helper=new Function('baseclass',bundle.helper)(Base),feedback=new Helper();const form={Map:FormMap,NamedSection:'NamedSection',GridSection:'GridSection',Value:'Value',ListValue:'ListValue',MultiValue:'MultiValue',Flag:'Flag',DynamicList:'DynamicList',DummyValue:'DummyValue',Button:'Button'};const pageModules=Object.fromEntries(Object.entries(bundle.page_modules||{}).map(([alias,source])=>[alias,new (new Function('baseclass','E','_',source)(Base,E,x=>x))()]));const View=new Function('view','form','uci','fs','ui','poll','network','rpc','dom','L','E','_','feedback',...Object.keys(pageModules),bundle.view)(Base,form,uci,mockedFS,ui,{add(fn,interval){tick=fn;window.previewAudit.interval=interval;}},{getHostHints(){return Promise.resolve({getMACHints(){return[];},getIPAddrByMACAddr(){return null;},getHostnameByMACAddr(){return null;}});}},{declare(spec){if(spec.object==='luci-rpc'&&spec.method==='getHostHints')return()=>Promise.resolve({});return()=>{writes.push({action:'uci.commit'});if(mode==='permission')return Promise.reject(Error('模拟权限不足'));if(mode!=='pending')status.applied_nonce=config.apply_nonce;return Promise.resolve({});};}},{},{url(p){return p.startsWith('admin/')?'/cgi-bin/luci/'+p:p;},resource(){return'/assets/unused.css';},require(name){if(/^routepilot\.runtime_[a-f0-9]{12}$/.test(name)){const Runtime=new Function('baseclass','fs','ui','poll','L','E','request','rpc',bundle.runtime)(Base,mockedFS,ui,{add(fn,interval){tick=fn;window.previewAudit.interval=interval;}},{...this,env:{cgi_base:'/cgi-bin/luci'}},E,{post(){writes.push({action:'simulated runtime upload'});return Promise.resolve({json:()=>({size:1024})});}},{getSessionID:()=> 'synthetic-preview-session'});return Promise.resolve(new Runtime());}if(!/^routepilot\.clients_[a-f0-9]{12}$/.test(name))throw Error('Preview module not allowed');const Client=new Function('baseclass','fs','ui','poll','L','E','_',bundle.clients)(Base,mockedFS,ui,{add(fn,interval){tick=fn;window.previewAudit.interval=interval;}},this,E,x=>x);return Promise.resolve(new Client());}},E,x=>x,feedback,...Object.values(pageModules));view=new View();window.previewView=view;const data=await view.load();if(generation!==serial)return;const node=await view.render(data);node.querySelectorAll('link').forEach(e=>e.remove());document.querySelector('#app').replaceChildren(node);if(view.handleSaveApply)document.querySelector('#app').append(E('div',{class:'cbi-page-actions'},[E('button',{class:'cbi-button cbi-button-apply',click:()=>view.handleSaveApply()},'保存并应用'),...(view.handleSave?[E('button',{class:'cbi-button',click:()=>view.handleSave()},'保存')]:[])]));if(tick)await tick();previewScope();window.previewReady=true;}
for(const [route,label]of routes)document.querySelector('.preview-tabs').append(E('a',{href:base+'/'+route+(params.has('baseline')?'?baseline='+params.get('baseline'):''),'aria-current':location.pathname===base+'/'+route?'page':null},label));document.querySelector('#scenario').value=mode;document.querySelector('#scenario').onchange=async e=>{mode=e.target.value;window.previewReady=false;await render();};
// Demo helpers exist only in the isolated adapter. Never open a real sign-in page.
document.addEventListener('click', event => {
  const a = event.target.closest('a[href]');
  if (a && a.origin !== location.origin) event.preventDefault();
}, true);
function demoAuthorization() {
  const draft = portableClients.findIndex(row => row.state === 'draft');
  if (draft < 0) return;
  const picker = document.querySelector('.imok-device-picker');
  if (picker) {
    picker.selectedIndex = draft;
    picker.dispatchEvent(new Event('change'));
  } else document.querySelectorAll('.imok-client-item')[draft]?.click();
  document.querySelector('[data-client-enroll]')?.click();
  const flow = document.querySelector('dialog[open] .imok-email-flow');
  if (!flow) return;
  const input = flow.querySelector('textarea');
  function simulate(value) {
    input.value = value;
    input.dispatchEvent(new Event('input'));
    input.focus();
  }
  flow.querySelector('.imok-email-source').replaceChildren(
    E('button', {type:'button', class:'btn', click:()=>simulate('https://example.invalid/')}, '模拟误贴网址'),
    E('button', {type:'button', class:'btn', click:()=>simulate('com.cloudflare.warp://example-team.cloudflareaccess.com/auth?token=synthetic')}, '模拟填入示例'),
    E('small', {}, '本地演示，无需真实授权。请勿粘贴个人凭据。')
  );
}
fetch('/source.json'+(params.has('baseline')?'?baseline='+params.get('baseline'):'')).then(r=>r.json()).then(async data=>{bundle=data;document.head.append(E('style',{'data-candidate-css':''},data.css));await render();
if (params.get('demo') === 'authorize' && location.pathname.endsWith('/clients')) demoAuthorization();
const current = document.querySelector('.preview-tabs [aria-current=page]');
if (current) current.parentElement.scrollLeft = Math.max(0,current.offsetLeft-70);
setInterval(()=>tick&&tick(),2000);}).catch(e=>{document.querySelector('#app').textContent='预览未完成：'+e.message;window.previewError=e.message;});
