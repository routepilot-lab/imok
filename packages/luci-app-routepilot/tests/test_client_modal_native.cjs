// Execute the exact target LuCI modal methods, not the permissive preview mock.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),{test}=require('node:test');
const root=path.join(__dirname,'..'),menu=JSON.parse(fs.readFileSync(path.join(root,'root/usr/share/luci/menu.d/luci-app-routepilot.json'))),view=fs.readFileSync(path.join(root,'htdocs/luci-static/resources/view',menu['admin/services/routepilot'].action.path+'.js'),'utf8');
const name=view.match(/L.require\('routepilot\.(clients_[a-f0-9]{12})'\)/)[1],source=fs.readFileSync(path.join(root,'htdocs/luci-static/resources/routepilot',name+'.js'),'utf8');
class Element{
 constructor(tag,attrs={},children=[]){this.tag=tag;this.attrs={...attrs};this.value=attrs.value||'';this.children=Array.isArray(children)?children:[children];this.classList={add:(...tokens)=>{for(const token of tokens){if(!token||/\s/.test(token))throw new DOMException('Invalid class token','InvalidCharacterError');this.attrs.class=((this.attrs.class||'')+' '+token).trim();}},remove:(...tokens)=>{this.attrs.class=(this.attrs.class||'').split(/\s+/).filter(v=>!tokens.includes(v)).join(' ');},contains:token=>(this.attrs.class||'').split(/\s+/).includes(token)};}
 setAttribute(k,v){this.attrs[k]=v;}replaceChildren(...children){this.children=children;}click(){this.attrs.click?.({detail:0});}addEventListener(type,listener){this.attrs[type]=listener;}
}
const E=(tag,attrs,children)=>new Element(tag,attrs,children);
function setup(){
 const dlg=E('div'),document={body:E('body'),removeEventListener(){}};
 const modalDiv={firstElementChild:dlg,focus(){},blur(){},querySelector(selector){
  assert.equal(selector,'.right > button, .right > .btn, .button-row > .btn');
  function find(node){if(!(node instanceof Element))return null;if(node.classList.contains('right')||node.classList.contains('button-row')){const b=node.children.find(c=>c instanceof Element&&(c.tag==='button'||c.classList.contains('btn')));if(b)return b;}for(const child of node.children){const b=find(child);if(b)return b;}return null;}
  return find(dlg);
 }};
 const dom={create:E,content(node,children){node.children=Array.isArray(children)?children:[children];},append(node,children){node.children.push(...(Array.isArray(children)?children:[children]));}};
 const ui=require('./fixtures/luci_modal_contract.cjs')(modalDiv,dom,document);return {ui,document,dlg,dom};
}
test('client modal passes distinct tokens to native LuCI classList.add',()=>{
 const env=setup(),match=source.match(/^([ ]*)function modal\(title,\s*children\)\s*\{[\s\S]*?^\1\}/m);assert.ok(match);
 const modal=new Function('ui','var exportCleanup=null;'+match[0]+';return modal;')(env.ui);modal('Client',[]);
 assert.ok(env.dlg.classList.contains('imok-dialog'));assert.ok(env.dlg.classList.contains('imok-client-dialog'));
});
test('native LuCI Escape activates the cancel button of all client modals',()=>{
 const phone={name:'Phone',id:'a'.repeat(32),organization:'example-team',service_auth_saved:true};
 for(const [name,next,args]of [['newClient','registerClient',[]],['registerClient','forgetServiceAuth',[phone]],['forgetServiceAuth','confirmAction',[phone]],['confirmAction','publishSubscription',[phone,'revoke']],['publishSubscription','exportClient',[phone]],['exportClient','draw',[phone]]]){
  const env=setup(),start=source.indexOf('  function '+name+'('),end=source.indexOf('  function '+next+'(',start);assert.ok(start>=0&&end>start);
  const footerMatch=source.match(/^([ ]*)function modalActions\(buttons\)\s*\{[\s\S]*?^\1\}/m),footer=footerMatch?new Function('E',footerMatch[0]+';return modalActions;')(E):undefined;
  const button=(label,click)=>E('button',{class:'btn',click},[label]),field=(label,input)=>E('label',{},[label,input]);
  const modal=(_,children)=>{env.dom.content(env.dlg,children);env.document.body.classList.add('modal-overlay-active');};
  const build=new Function('E','button','field','modal','ui','modalActions','document','dirty','currentModal','data','_','var exportCleanup=null;'+source.slice(source.indexOf('  function emailDraft('),source.indexOf('  function newClient('))+source.slice(start,end)+';return '+name+';');
  const open=build(E,button,field,modal,env.ui,footer,env.document,()=>false,()=>true,{team:{name:'example-team'},capabilities:{service_token:true}}, x=>x);
  open(...args);
  const credential=env.dlg.children.flatMap(e=>e.children||[]).flatMap(e=>e.children||[]).find(e=>e.attrs?.type==='password');
  if(name==='registerClient'){assert.ok(credential);credential.value='synthetic-credential';}
  env.ui.cancelModal({key:'Escape'});assert.ok(!env.document.body.classList.contains('modal-overlay-active'),name+' has no working native Escape cancel');
  if(credential)assert.equal(credential.value,'');
 }
});

test('email enrollment resumes only the selected draft and explains common paste errors', () => {
 const start=source.indexOf('  function emailDraft('), end=source.indexOf('  function forgetServiceAuth(');
 const tab=new Map(), win={sessionStorage:{
   getItem:key=>tab.get(key), setItem:(key,id)=>tab.set(key,id), removeItem:key=>tab.delete(key)
 }};
 const row={name:'Phone',id:'b'.repeat(32),organization:'example-team',service_auth_saved:true};
 let dialog;
 const open=new Function('window','E','data','field','button','modal','modalActions','modalError','ui','_',
   source.slice(start,end)+';return registerClient;')(
   win,E,{capabilities:{service_token:true}},(label,input)=>E('label',{},[label,input]),
   (label,click)=>E('button',{click},label),(_,items)=>{dialog=E('div',{},items);},
   items=>E('div',{},items),(node,error)=>{node.hidden=false;node.textContent=error.message;},
   {hideModal(){}},x=>x);
 function nodes(node) {
   return node instanceof Element ? [node,...node.children.flatMap(nodes)] : [];
 }
 const find=pred=>nodes(dialog).find(pred);
 open(row);
 const method=find(e=>e.tag==='select');
 assert.equal(method.value,'saved');
 method.value='email';method.attrs.change();
 const link=find(e=>e.tag==='a'&&e.attrs.href.endsWith('/warp'));
 assert.equal(link.attrs.target,'_blank');
 link.click();
 assert.deepEqual([...tab.values()],[row.id]);
 open({...row,id:'c'.repeat(32)});
 assert.equal(find(e=>e.tag==='select').value,'saved');
 open(row);
 assert.equal(find(e=>e.tag==='select').value,'email');
 const input=find(e=>e.tag==='textarea'), error=find(e=>e.attrs.role==='alert');
 for(const [value,pattern] of [['123456',/验证码/],['https://example.invalid/',/网页地址/],
   ['com.cloudflare.warp://other.cloudflareaccess.com/auth?token=synthetic',/当前团队/],
   ['com.cloudflare.warp://example-team.cloudflareaccess.com/auth?token=',/整条链接/]]) {
   input.value=value;input.attrs.input();assert.match(error.textContent,pattern);
 }
 input.value='com.cloudflare.warp://example-team.cloudflareaccess.com/auth?token=synthetic';
 input.attrs.input();assert.equal(error.hidden,true);
 assert.equal(find(e=>e.attrs['aria-current']==='step').children[1],'确认注册');
 assert.deepEqual([...tab.values()],[row.id]);
 find(e=>e.tag==='button'&&e.children[0]==='改用已保存的服务授权，免填链接').click();
 assert.equal(find(e=>e.tag==='select').value,'saved');
 assert.equal(input.value,'');assert.equal(tab.size,0);
 find(e=>e.tag==='button'&&e.children[0]==='取消').click();
 assert.equal(input.value,'');assert.equal(tab.size,0);
});

test('only direct export can request a temporary port and always requires confirmation', () => {
 const ports=source.slice(source.indexOf('function clientPorts('),source.indexOf('function validClientList('));
 const code=source.slice(source.indexOf('  function exportClient('),source.indexOf('  function draw('));
 for(const protocol of ['wireguard','masque']) {
   for(const mode of ['direct','subscription']) {
     if(protocol==='wireguard'&&mode==='subscription')continue;
     let picker,reveal;
     const requests=[];
     const open=new Function('E','field','button','modal','modalActions','dirty','request','currentModal','_',
       ports+code+';return exportClient;')(
       E,(_,input)=>{picker=input;},(label,click)=>{if(label.startsWith('确认显示'))reveal=click;return E('button');},
       ()=>{},()=>{},()=>false,(action,payload)=>{requests.push([action,payload]);return Promise.resolve({});},
       ()=>false,x=>x);
     const row={id:'a'.repeat(32),protocol,settings:{port:protocol==='wireguard'?2408:443}};
     open(row,mode);assert.equal(requests.length,0);
     if(mode==='direct') {
       assert.ok(picker.children.some(o=>o.attrs.value==='4500'));
       assert.ok(!picker.children.some(o=>o.attrs.value===String(row.settings.port)));
       picker.value='4500';
     } else assert.equal(picker,undefined);
     reveal();
     assert.deepEqual(requests,[[mode==='direct'?'export':'subscription_link',
       {id:row.id,confirm:true,...(mode==='direct'?{trial_port:4500}:{})}]]);
   }
 }
});
