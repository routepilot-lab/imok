// Exercise the real routing/device form, including draft-exit writes; no router calls.
const fs = require('node:fs'),
  path = require('node:path'),
  vm = require('node:vm');
const harness = fs
  .readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8')
  .split('(async()=>{')[0];
const cases = String.raw`
(async()=>{
 const pageRouting = pageModules.pageRouting;
 const before = JSON.stringify(config), callsBefore = commandCalls.length;
 config.backend = 'masque'; config.ipv6_mode = 'proxy';
 config.ipv6_proxy_exits = JSON.stringify({[netA]:['2606:4700:4700::1111']});
 assert.equal(pageRouting.ipv6ProxyStatus(uci, 'usa').available, true, 'legacy exit alias resolves its registered UUID');
 assert.equal(pageRouting.ipv6ProxyStatus(uci, netA.toUpperCase()).available, true);
 assert.equal(pageRouting.ipv6ProxyStatus(uci, netB).available, false, 'an exit name or catalogue entry never grants capability');
 config.backend = 'worker';
 assert.equal(pageRouting.ipv6ProxyStatus(uci, netA).available, false);
 assert.match(pageRouting.ipv6ProxyStatus(uci, netA).message, /Workers/);
 config.backend = 'masque'; config.ipv6_proxy_exits = '{broken';
 assert.equal(pageRouting.ipv6ProxyStatus(uci, netA).available, false);
 assert.deepEqual(Array.from(pageRouting.ipv6ExpectedAddresses('2606:4700:4700::1111, 2606:4700:4700:0:0:0:0:1111')), ['2606:4700:4700:0:0:0:0:1111'], 'equivalent addresses are deduplicated');
 for(const invalid of ['192.0.2.1','::','::1','fc00::1','fe80::1%br-lan','2001:db8::1','2606:4700::/32','[2606:4700::1]:443','2606:::1','2606:4700:4700:0:0:0:0:0:1'])
  assert.throws(()=>pageRouting.ipv6ExpectedAddresses(invalid), undefined, invalid);
 assert.equal(commandCalls.length, callsBefore);

 config.ipv6_proxy_exits = JSON.stringify({[netA]:['2606:4700:4700::1111']});
 location.pathname='/admin/services/routepilot/cloudflare/routing';
 const routing=await new View().render([null,null,[],directory]);
 const option=name=>lastMap.children[0].children.find(o=>o.option===name);
 const mode=option('ipv6_mode'), expected=option('_ipv6_proxy_expected'), exit=option('exit');
 assert.deepEqual(mode.keylist, ['block','proxy','direct']);
 assert.ok(!option('ipv6_proxy_exits'), 'raw capability JSON is never exposed');
 assert.equal(selections._ipv6_proxy_expected, '2606:4700:4700::1111');
 assert.ok(routing.textContent.includes('当前出口已登记 IPv6 核验地址'));
 const notice=routing.find(e=>e.attrs.class==='imok-notice'&&e.textContent.includes('IPv6'));
 selections.exit=netB; exit.onchange({},'main',netB);
 assert.match(notice.textContent,/尚未登记/); assert.equal(notice.attrs['data-tone'],'warning');
 assert.equal(expected.validate('main','2606:4700:4700::1001'),true);
 expected.write('main','2606:4700:4700::1001,2606:4700:4700::1001');
 let saved=JSON.parse(config.ipv6_proxy_exits);
 assert.deepEqual(saved[netA],['2606:4700:4700::1111'], 'writing the draft exit preserves other entries');
 assert.deepEqual(saved[netB],['2606:4700:4700:0:0:0:0:1001']);
 assert.equal(config.exit,'usa','editing IPv6 registration does not change selected exit by itself');
 assert.equal(config.lan_mode,undefined,'IPv4 split mode is untouched');
 expected.write('main',''); saved=JSON.parse(config.ipv6_proxy_exits);
 assert.ok(!(netB in saved), 'blank removes only the selected exit registration');
 assert.ok(netA in saved);
 selections.exit='default'; delete config.vnet_default;
 assert.match(expected.validate('main','2606:4700:4700::1001'),/虚拟网络/);
 assert.throws(()=>expected.write('main','2606:4700:4700::1001'));
 config.ipv6_mode='block'; selections.ipv6_mode='block';
 const savedBlock=JSON.stringify(config);
 assert.equal(expected.validate('main',''),true,'IPv4-only/default exits can still save block mode');
 expected.write('main',''); assert.equal(JSON.stringify(config),savedBlock);
 const widget={value:'2606:4700:4700::1001',getValue(){return this.value;},setValue(value){this.value=value;},triggerValidation(){}};
 expected.getUIElement=()=>widget;
 selections.exit=netB; exit.onchange({},'main',netB);
 assert.equal(widget.value,'');
 widget.value='2606:4700:4700::2001';
 selections.exit=netA; exit.onchange({},'main',netA);
 assert.equal(widget.value,'2606:4700:4700::1001','switching exits retains the unsaved IPv6 address draft per UUID');
 selections.exit=netB; exit.onchange({},'main',netB);
 assert.equal(widget.value,'2606:4700:4700::2001');
 assert.equal(JSON.stringify(config),savedBlock,'draft exit/address navigation does not save settings');
 assert.equal(commandCalls.length,callsBefore,'render, selection and validation never submit commands');

 const nativeExec=mockedFS.exec; let preflightCalls=0;
 mockedFS.exec=function(program,args){
  if(program==='/usr/libexec/routepilot-ipv6-preflight'){
   preflightCalls++; assert.deepEqual(Array.from(args),[]);
   return Promise.resolve({code:0,stdout:JSON.stringify({state:'ready',message:'已保存设置可进行 IPv6 出口核验。',checks:[{id:'forward',label:'IPv6 转发',ok:true,message:'已开启'}]})});
  }
  return nativeExec(program,args);
 };
 const button=routing.find(e=>e.tag==='button'&&e.textContent==='检查 IPv6 代理条件（只读）');
 assert.ok(button); assert.equal(preflightCalls,0);
 const beforeCheck=JSON.stringify(config); await button.attrs.click();
 assert.equal(preflightCalls,1); assert.equal(button.disabled,false);
 assert.ok(routing.textContent.includes('已保存设置可进行 IPv6 出口核验。'));
 assert.ok(routing.textContent.includes('IPv6 转发：已开启'));
 assert.equal(JSON.stringify(config),beforeCheck,'preflight never saves configuration');
 mockedFS.exec=nativeExec;

 location.pathname='/admin/services/routepilot/cloudflare/devices';
 await new View().render([null,null,[],directory]);
 const device=lastMap.children[0].children.find(o=>o.option==='ipv6_mode');
 assert.deepEqual(device.keylist,['inherit','block','proxy','direct']);
 assert.equal(device.default,'inherit');
 console.log('IPv6 UI: exit gating, draft UUID registration, preservation/removal, input checks and explicit read-only preflight passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
`;
vm.runInNewContext(
  harness + cases,
  { require, __dirname, console, Buffer, TextEncoder, setImmediate, process },
  { filename: __filename }
);
