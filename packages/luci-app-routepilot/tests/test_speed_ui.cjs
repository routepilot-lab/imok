// Use the real account view, synthetic runtime status, and an in-memory request receiver.
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const harness = fs.readFileSync(path.join(__dirname, 'test_feedback_render.cjs'), 'utf8').split('(async()=>{')[0];
const cases = String.raw`
(async()=>{
  location.pathname='/admin/services/routepilot/cloudflare/account';
  const writes=[],commands=[],originalExec=mockedFS.exec.bind(mockedFS),originalWrite=mockedFS.write.bind(mockedFS);
  mockedFS.write=(target,value)=>{
    if(target.includes('speed-compare-input-')){writes.push(JSON.parse(value).payload);return Promise.resolve();}
    return originalWrite(target,value);
  };
  mockedFS.exec=(target,args)=>{
    if(target==='/usr/libexec/routepilot'&&args[0]==='speed-compare'){
      commands.push(args);
      return Promise.resolve({code:0,stdout:JSON.stringify({state:"submitted",id:"synthetic",request_id:args[1].split(":")[0]})});
    }
    return originalExec(target,args);
  };
  current={...current,time:Date.now()/1000,backend:'masque',protocol:'MASQUE',protocol_managed:true,state:'preparing'};
  const view=await new View().render([null,null,[],directory,null,{nodes:[]},null,{}]);
  await tick();
  const start=view.find(e=>e.tag==='button'&&e.textContent==='对比 MASQUE 与 WireGuard');
  const overview=view.find(e=>e.tag==='a'&&e.textContent==='前往总览');
  assert.ok(start.disabled);
  assert.ok(view.textContent.includes('结束登录准备'));
  assert.ok(!overview.hidden);
  assert.equal(overview.attrs.href,'/admin/services/routepilot/overview');
  current={...current,time:Date.now()/1000,state:'running'};
  await tick();
  assert.ok(start.disabled);
  assert.ok(view.textContent.includes('协议由 Cloudflare 组织管理，无法切换测速'));
  assert.ok(overview.hidden);
  current={...current,time:Date.now()/1000,protocol_managed:false};
  await tick();
  assert.ok(!start.disabled);
  const readyStatus=current;
  for(const flags of [{recovering:true},{line_wait:true},{tunnel_status:'unknown'},{egress_guard:'blocking'}]){
    current={...readyStatus,...flags};
    await tick();
    assert.ok(start.disabled);
  }
  current=readyStatus;
  await tick();
  assert.ok(!start.disabled);
  start.attrs.click();
  assert.deepEqual(commands,[]);
  assert.ok(lastModal.textContent.includes('受保护设备保持断网'));
  assert.ok(lastModal.textContent.includes('400 MB'));
  const confirm=lastModal.find(e=>e.tag==='button'&&e.textContent==='开始测速');
  await confirm.attrs.click();
  assert.equal(commands.length,1);
  assert.equal(JSON.stringify(writes),JSON.stringify([{kind:'protocol',targets:['MASQUE','WireGuard']}]));
  assert.ok(start.disabled);
  const read=mockedFS.read.bind(mockedFS);
  mockedFS.read=(target)=>target.endsWith('/speed-compare.json')
    ? Promise.resolve(JSON.stringify({
      id:'synthetic',kind:'protocol',state:'done',targets:['MASQUE','WireGuard'],rows:[
        {target:'MASQUE',state:'done',measurement_version:2,https_connect_median_ms:40,average_mbps:260,
          connect_attempts:5,connect_successes:1,connect_timeouts:4,unstable:true,
          short_sample:true,elapsed:2.3,seconds_mbps:[200,280],exit_ip:'9.9.9.9',
          cpu_busy_percent:25.5,cpu_busiest_core_percent:98}
      ]
    }))
    : read(target);
  await tick();
  assert.ok(view.textContent.includes('路由器 CPU 平均 25.5%'));
  assert.ok(view.textContent.includes('最忙核心 98%'));
  for(const text of ['建连不稳定','建连 1/5','超时 4','短样本','采样 2.3 s','200–280 Mbps'])
    assert.ok(view.textContent.includes(text),text);

  location.pathname='/admin/services/routepilot/cloudflare/routing';
  current={...current,time:Date.now()/1000,state:'preparing'};
  mockedFS.read=read;
  const routing=await new View().render([null,null,[],directory,null,{nodes:[]},null,{}]);
  await tick();
  const allExits=routing.find(e=>e.tag==='button'&&e.textContent==='全部出口测速');
  const routingOverview=routing.find(e=>e.tag==='a'&&e.textContent==='前往总览');
  assert.ok(allExits.disabled);
  assert.ok(!routingOverview.hidden);
  assert.ok(routing.textContent.includes('结束登录准备'));
  current={...current,time:Date.now()/1000,state:'running'};
  await tick();
  assert.ok(!allExits.disabled);
  assert.ok(routingOverview.hidden);
  mockedFS.read=target=>target.endsWith('/speed-compare.json')
    ? Promise.resolve(JSON.stringify({
      id:'routes',kind:'exit',state:'done',targets:[netA,netB],rows:[
        {target:netA,state:'done',measurement_version:2,https_connect_median_ms:128,
          stable_mbps:56.4,average_mbps:54,exit_ip:'192.0.2.5',cpu_busy_percent:12},
        {target:netB,state:'skipped'}
      ]
    }))
    : read(target);
  await tick();
  const row=routing.querySelector('.imok-metric-row');
  assert.equal(row.children.length,5);
  assert.ok(row.children[2].textContent.includes('128 ms'));
  assert.ok(row.children[3].textContent.includes('56.4 Mbps'));
  assert.ok(!row.textContent.includes('192.0.2.5'));
  assert.ok(routing.textContent.includes('已跳过'));
  const extra=routing.querySelector('.imok-metric-extra');
  const more=row.querySelector('.imok-row-detail');
  assert.equal(more.attrs['aria-controls'],extra.attrs.id);
  assert.ok(extra.hidden);
  more.attrs.click();
  assert.equal(more.attrs['aria-expanded'],'true');
  assert.ok(!extra.hidden);
  assert.ok(extra.textContent.includes('192.0.2.5'));
  more.attrs.click();
  assert.ok(extra.hidden);
  assert.equal(more.attrs['aria-expanded'],'false');
  assert.equal(commands.length,1);
  console.log('Protocol comparison: managed gate, explicit confirmation, traffic estimate and bound request passed.');
})().catch(e=>{console.error(e);process.exitCode=1;});
`;
vm.runInNewContext(harness+cases,{require,__dirname,console,Buffer,TextEncoder,setImmediate,process},{filename:__filename});
