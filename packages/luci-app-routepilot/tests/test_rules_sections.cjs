// Exercise rules navigation, source drafts and long-lived personal operations in the real view.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const harness=fs.readFileSync(path.join(__dirname,'test_feedback_render.cjs'),'utf8').split('(async()=>{')[0];
const cases=String.raw`
(async()=>{
 const sourceRevision='a'.repeat(64),originalCustom=['keep.example.com'];
 Object.assign(config,{china_url:'https://old.example.com/china',china_domains_url:'https://old.example.com/direct',gfw_url:'https://old.example.com/proxy',whitelist_url:'https://old.example.com/white',update_hours:'168',custom_direct_domains:originalCustom.slice(),custom_proxy_domains:['proxy.example.com'],custom_direct_ips:['1.0.1.0/24'],custom_proxy_ips:['8.8.8.0/24']});
 let source=sourceRevision,overlay=1,effective=1;const added=[],excluded=[],sourceRows=['base.example.com','shared.example.com'];
 const preset={id:'china-mirror',label:'示例官方分发镜像，可能滞后',kinds:['china'],url:'https://mirror.example.com/china',project:'example/list',mirror:true};
 function info(){return {current:{revision:source,time:1,counts:{gfw:sourceRows.length},sources:{china:'https://downloaded.example.com/china'},hashes:{china:'b'.repeat(64)},changes:{gfw:{added:1,removed:0}}},effective:{revision:String(effective).padStart(64,'f'),counts:{gfw:sourceRows.length+added.length-excluded.length}},overrides:{revision:String(overlay).padStart(64,'e'),counts:{gfw:{added:added.length,excluded:excluded.length}}},application:{state:'applied',revision:String(effective).padStart(64,'f')},schedule:{hours:Number(config.update_hours),state:'scheduled',last_success_at:1,next_due_at:9999999999},source_presets:[preset]};}
 const requests={},inputs=[],actions=[];const originalExec=mockedFS.exec.bind(mockedFS),originalWrite=mockedFS.write.bind(mockedFS);
 mockedFS.write=(p,text,mode)=>{if(p.includes('/requests/rules-input-')){const body=JSON.parse(text);requests[body.request_id]=body.payload;inputs.push({p,mode,payload:body.payload});return Promise.resolve();}return originalWrite(p,text,mode);};
 mockedFS.exec=(p,args)=>{if(p==='/usr/libexec/routepilot'&&args[0].startsWith('rules-')){actions.push(args);if(args[0]==='rules-info')return Promise.resolve({code:0,stdout:JSON.stringify(info())});const id=args[1].split(':')[0],q=requests[id],meta=info();if(q.revision!==source||q.overrides_revision!==meta.overrides.revision)return Promise.resolve({code:1,stderr:'规则版本已变化'});if(args[0]==='rules-edit'){assert.deepEqual(Object.keys(q).sort(),['action','kind','overrides_revision','revision','value']);assert.equal(q.kind,'gfw');const remove=(list,v)=>{const i=list.indexOf(v);if(i>=0)list.splice(i,1);};if(q.action==='add'){remove(excluded,q.value);if(!added.includes(q.value))added.push(q.value);}else if(q.action==='exclude'){remove(added,q.value);if(!excluded.includes(q.value))excluded.push(q.value);}else if(q.action==='restore')remove(excluded,q.value);else if(q.action==='remove_added')remove(added,q.value);else throw Error('unexpected action');overlay++;effective++;return Promise.resolve({code:0,stdout:JSON.stringify({request_id:id,revision:source,overrides_revision:info().overrides.revision,effective_revision:info().effective.revision,message:'个人覆盖已保存，订阅更新会保留'})});}assert.equal(args[0],'rules-query');let rows=q.kind==='gfw'?(q.view==='personal_added'?added:q.view==='personal_excluded'?excluded:q.view==='effective'?[...new Set([...sourceRows,...added])].filter(v=>!excluded.includes(v)):sourceRows):[];rows=rows.filter(v=>!q.search||v.includes(q.search)).slice().sort();const origins={};for(const value of rows)origins[value]=excluded.includes(value)?'excluded':added.includes(value)?'personal':'subscription';return Promise.resolve({code:0,stdout:JSON.stringify({request_id:id,...q,total:rows.length,pages:1,entries:rows.slice(0,100),origins})});}return originalExec(p,args);};
 uci.save=()=>Promise.resolve();let view,node;const button=name=>node.find(e=>e.tag==='button'&&e.textContent===name),control=name=>node.find(e=>e.attrs['aria-label']===name);
 async function mount(section){location.pathname='/admin/services/routepilot/rules'+(section?'/'+section:'');view=new View();node=await view.render([null,null,[]]);await new Promise(setImmediate);const nav=node.find(e=>e.attrs['aria-label']==='规则与更新页面'),active=nav.children.filter(e=>e instanceof Element&&e.tag==='a'&&e.attrs['aria-current']==='page');assert.equal(active.length,1);assert.equal(active[0].attrs.href,'/admin/services/routepilot/rules/'+(section||'overview'));const names={overview:'更新概况',sources:'来源与频率',manage:'规则管理',custom:'自定义分流'},title=names[section||'overview'];assert.ok(node.find(e=>e.tag==='h2'&&e.textContent===title),'page retains one semantic main heading');assert.equal(node.find(e=>e.tag==='h3'&&e.textContent===title),null,'content must not repeat the page name in another card heading');return node;}
 // The old URL remains the overview, with four working secondary routes and no full-page save.
 await mount('');assert.equal(node.attrs['data-page'],'rules-overview');assert.equal(view.handleSaveApply,null);assert.equal(view.handleSave,null);assert.ok(node.textContent.includes('当前下载版本来源与校验摘要'));assert.ok(node.find(e=>e.tag==='a'&&e.textContent==='编辑来源与频率'&&e.attrs.href.endsWith('/rules/sources')));
 for(const section of ['overview','sources','manage','custom']){assert.ok(node.find(e=>e.tag==='a'&&e.attrs.href==='/admin/services/routepilot/rules/'+section));assert.equal(menu['admin/services/routepilot/rules/'+section].hidden,true);}
 assert.ok(!node.find(e=>e.attrs['aria-label']==='规则内容范围'));assert.equal(actions.filter(a=>a[0]==='rules-query').length,0,'overview does not fetch full rule contents');
 // A stale receipt must neither finish the new request nor leave the user waiting forever.
 const realNow=Date.now, savedRead=mockedFS.read.bind(mockedFS);
 let receipt={request_id:'previous',state:'success',phase:'old result'};
 mockedFS.read=p=>p.endsWith('/update.json')?Promise.resolve(JSON.stringify(receipt)):savedRead(p);
 const submitted=await button('立即更新已保存来源').attrs.click();
 assert.ok(submitted.nonce);
 const receivedAt=Date.now();
 Date.now=()=>receivedAt+46000;
 await tick();
 assert.match(lastModal.textContent,/尚未确认后台是否接收/);
 const reread=lastModal.find(e=>e.tag==='button'&&e.textContent==='重新读取实际状态');
 assert.ok(reread);
 await reread.attrs.click();
 assert.equal(config.update_nonce,submitted.nonce);
 assert.doesNotMatch(lastModal.textContent,/old result/);
 receipt={request_id:submitted.nonce,state:'success',phase:'matching result'};
 await tick();
 assert.match(lastModal.textContent,/matching result/);
 Date.now=realNow;
 const failed=await button('立即更新已保存来源').attrs.click();
 receipt={request_id:failed.nonce,state:'failed',phase:'更新任务未启动，保留现有规则并按计划重试'};
 await tick();
 assert.match(lastModal.textContent,/更新任务未启动/);
 assert.doesNotMatch(lastModal.textContent,/尚未确认后台是否接收/);
 mockedFS.read=savedRead;
 // Sources are editable on their own page. A preset changes only the input draft.
 await mount('sources');assert.ok(node.textContent.includes('当前已保存地址：https://old.example.com/china'));assert.ok(node.textContent.includes('已下载版本来源：https://downloaded.example.com/china'));assert.ok(node.textContent.includes('可能有缓存延迟'));
 const sourceFields=lastMap.children[0].children.map(o=>o.option).sort();assert.deepEqual(sourceFields,['china_domains_url','china_url','gfw_url','update_hours','whitelist_url']);
 const picker=control('中国 IP订阅预设');assert.equal(picker.children.length,2);assert.equal(picker.attrs['data-selected'],'none');picker.value=preset.id;picker.listeners.change();assert.equal(picker.attrs['data-selected'],'preset');const chinaField=node.find(e=>e.attrs.id==='cbi-routepilot-main-china_url'),widget=chinaField.find(e=>e.attrs.class==='rp-rule-source-field').children[1];assert.equal(widget.value,preset.url);assert.equal(config.china_url,'https://old.example.com/china');await button('刷新规则状态').attrs.click();assert.equal(widget.value,preset.url,'catalog refresh preserves a pending preset draft');
 const keepCustom=JSON.stringify(config.custom_direct_domains),oldApply=config.apply_nonce;let saves=0;view.map.save=()=>{saves++;return Promise.resolve();};await view.requestRulesUpdate();assert.equal(saves,0,'explicit update must not parse unsaved source fields');assert.equal(config.china_url,'https://old.example.com/china');assert.equal(config.apply_nonce,oldApply,'update nonce does not impersonate applying other settings');
 widget.value=preset.url;widget.listeners.input();await button('刷新规则状态').attrs.click();assert.equal(picker.value,'custom','manual mode remains selected even when its URL equals a preset');assert.equal(picker.attrs['data-selected'],'custom');widget.value='https://custom.example.com/china';widget.listeners.input();assert.equal(picker.value,'custom');assert.equal(picker.attrs['data-selected'],'custom');view.map.save=()=>{saves++;config.china_url=widget.value;config.update_hours='24';return Promise.resolve();};await view.applySettings();assert.equal(saves,1);assert.equal(config.china_url,'https://custom.example.com/china');assert.equal(JSON.stringify(config.custom_direct_domains),keepCustom);assert.ok(node.textContent.includes('当前已保存地址：https://custom.example.com/china'));
 // Always-direct/proxy lists have an isolated form, rather than personal category overlays.
 const beforeCustomQueries=actions.length;await mount('custom');assert.deepEqual(lastMap.children[0].children.map(o=>o.option).sort(),['custom_direct_domains','custom_direct_ips','custom_proxy_domains','custom_proxy_ips']);assert.equal(actions.length,beforeCustomQueries,'custom lists do not read unrelated catalog/preset data');assert.ok(!node.find(e=>e.attrs.id==='cbi-routepilot-main-china_url'));assert.ok(node.textContent.includes('订阅更新不会清空'));
 // Manage rows operate on personal overlays, never downloaded subscription text or UCI lists.
 await mount('manage');assert.equal(view.handleSaveApply,null);assert.ok(node.textContent.includes('本分类覆盖只影响使用该分类的分流模式'));assert.ok(node.textContent.includes('常规“导出配置”不包含个人新增和排除'));assert.ok(node.find(e=>e.tag==='a'&&e.attrs.href==='/admin/services/routepilot/rules/custom'));
 control('规则分类').value='gfw';await control('规则分类').listeners.change();assert.equal(control('规则内容范围').value,'effective');
 const row=value=>node.find(e=>e.attrs.class==='rp-rule-entry rp-rule-entry-manage'&&e.children.some(c=>c instanceof Element&&c.tag==='code'&&c.textContent===value));
 const mutationCount=()=>actions.filter(a=>a[0]==='rules-edit').length;
 control('个人新增规则').value='mine.example.com';button('新增到本分类').attrs.click();assert.equal(mutationCount(),0);assert.ok(lastModal.textContent.includes('长期保留'));assert.ok(lastModal.textContent.includes('始终直连或代理'));
 await lastModal.find(e=>e.tag==='button'&&e.textContent==='确认变更').attrs.click();assert.equal(mutationCount(),1);assert.ok(row('mine.example.com').textContent.includes('个人新增'));assert.equal(control('个人新增规则').value,'');assert.equal(config.china_url,'https://custom.example.com/china');assert.equal(JSON.stringify(config.custom_direct_domains),keepCustom);
 const beforeExclude=info().overrides.revision;row('base.example.com').find(e=>e.tag==='button'&&e.textContent==='长期排除').attrs.click();assert.equal(mutationCount(),1);assert.ok(lastModal.textContent.includes('订阅更新不会把它重新加入'));await lastModal.find(e=>e.tag==='button'&&e.textContent==='确认变更').attrs.click();assert.equal(mutationCount(),2);assert.equal(inputs.filter(x=>x.payload.action==='exclude')[0].payload.overrides_revision,beforeExclude);assert.equal(row('base.example.com'),null);assert.ok(row('mine.example.com'));
 // A later subscription revision refresh keeps the personal additions/exclusions on display.
 source='b'.repeat(64);sourceRows.push('upstream.example.com');effective++;await button('刷新规则状态').attrs.click();assert.equal(row('base.example.com'),null);assert.ok(row('mine.example.com'));assert.ok(row('upstream.example.com'));
 control('规则内容范围').value='personal_excluded';await control('规则内容范围').listeners.change();assert.ok(row('base.example.com').textContent.includes('已排除'));row('base.example.com').find(e=>e.tag==='button'&&e.textContent==='撤销排除').attrs.click();await lastModal.find(e=>e.tag==='button'&&e.textContent==='确认变更').attrs.click();assert.equal(excluded.length,0);
 control('规则内容范围').value='personal_added';await control('规则内容范围').listeners.change();row('mine.example.com').find(e=>e.tag==='button'&&e.textContent==='删除个人新增').attrs.click();assert.ok(lastModal.textContent.includes('如果当前订阅也包含'));await lastModal.find(e=>e.tag==='button'&&e.textContent==='确认变更').attrs.click();assert.equal(added.length,0);
 // A dialog retains its source/overlay versions; a refresh race must not edit the newer rules.
 control('规则内容范围').value='effective';await control('规则内容范围').listeners.change();row('shared.example.com').find(e=>e.tag==='button'&&e.textContent==='长期排除').attrs.click();const expected=source;source='c'.repeat(64);const beforeRace=mutationCount();await lastModal.find(e=>e.tag==='button'&&e.textContent==='确认变更').attrs.click();assert.equal(mutationCount(),beforeRace+1);assert.equal(inputs.at(-2).payload.revision,expected);assert.equal(excluded.length,0);assert.ok(node.textContent.includes('规则变更未完成：规则版本已变化'));assert.equal(control('个人新增规则').disabled,false);
 location.pathname='/admin/services/routepilot/backup';const backup=await new View().render([null,null,[]]);assert.ok(backup.find(e=>e.tag==='details'&&e.textContent.includes('请单独保留个人规则新增和排除')));assert.ok(backup.textContent.includes('WARP 更新检查频率'));assert.ok(backup.textContent.includes('客户端独立身份及私密订阅凭据'));assert.ok(backup.textContent.includes('文件上限 256 KiB'));
 console.log('Rules sections: secondary routes, isolated source/custom forms, editable presets, saved-only updates and revision-bound personal CRUD passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
`;
vm.runInNewContext(harness+cases,{require,__dirname,console,Buffer,Date,TextEncoder,setImmediate,process},{filename:__filename});
