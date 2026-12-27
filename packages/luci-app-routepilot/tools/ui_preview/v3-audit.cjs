// Run against tools/ui_preview/server.py only. Do not accept a remote target.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const origin = 'http://127.0.0.1:18767';
const base = origin + '/cgi-bin/luci/admin/services/routepilot/';
const routes = {
  overview: '.v3-stats',
  'cloudflare/account': '.vp-desk .vp-heading h3:text-is("WARP 主线路")',
  'cloudflare/endpoint': '.vp-desk .vp-heading h3:text-is("入口候选")',
  'cloudflare/routing': '.vp-desk .vp-heading h3:text-is("家庭共享出口")',
  'cloudflare/devices': '.vp-desk .vp-heading h3:text-is("家庭设备")',
  'cloudflare/dns': '.vp-desk .vp-heading h3:text-is("DNS 解析")',
  'cloudflare/workers': '.vp-desk .vp-heading h3:text-is("Workers 备用线路")',
  'rules/manage': '.v3-groups',
  'rules/custom': '.v3-groups',
  'rules/overview': '.v3-groups',
  'rules/sources': '.v3-groups',
  clients: '.vp-desk .vp-heading h3:text-is("我的客户端")',
  runtime: '.vp-desk .vp-heading h3:text-is("WARP 运行组件")',
  backup: '.vp-desk .vp-heading h3:text-is("配置备份")',
  'overview#imok-check': '.vp-desk .vp-heading h3:text-is("逐项结果")',
  'overview#imok-network-diagnostics': '.vp-desk .vp-heading h3:text-is("网站与 DNS 检测")',
  'overview#imok-speed': '.vp-desk .vp-heading h3:text-is("对比测速")',
  'overview#imok-runtime-diagnostics': '.vp-desk .vp-heading h3:text-is("事件记录")',
  'cloudflare/routing#imok-scope': '.vp-desk .vp-heading h3:text-is("策略预览")',
  'cloudflare/routing#imok-ipv6': '.vp-desk .vp-heading h3:text-is("IPv6 默认策略")',
  'cloudflare/account#imok-protection': '.vp-desk .vp-heading h3:text-is("运行保护")',
  'cloudflare/account#imok-protocol': '#widget-warp_protocol',
  'cloudflare/dns#imok-bootstrap': '.v3-boot[open]'
};
async function run() {
  const browser = await chromium.launch({
    executablePath:
      process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
  });
  const errors = [];
  const p = await browser.newPage({ serviceWorkers: 'block' });
  p.setDefaultTimeout(3500);
  p.on('pageerror', (e) => errors.push([p.url(), e.message]));
  await p.route('**/*', (r) => {
    if (new URL(r.request().url()).origin === origin) return r.continue();
    errors.push('blocked external request');
    return r.abort();
  });
  // Optional locally cached LuCI DOM renderer. Do not boot the RPC, polling or
  // session code, and do not bundle any firmware assets with the plugin.
  if (process.env.LUCI_CORE) {
    const fs = require('node:fs');
    const raw = fs.readFileSync(process.env.LUCI_CORE, 'utf8');
    const part = (a, b) => {
      const i = raw.indexOf(a),
        j = raw.indexOf(b, i);
      assert(i >= 0 && j > i);
      return raw.slice(i, j);
    };
    const cls = part('const env=', ';const Headers=Class.extend');
    const dom = part('const DOM=Class.singleton', ';const Session=Class.singleton');
    const fixture = fs.readFileSync(require('node:path').join(__dirname, 'client.js'), 'utf8');
    const injected =
      'const nativeE=(()=>{' +
      cls +
      ';const domParser=new DOMParser();' +
      dom +
      ';return DOM.create.bind(DOM)})();';
    const start = fixture.indexOf('function E(tag,attrs,children)');
    const end = fixture.indexOf('class Base', start);
    assert(start >= 0 && end > start);
    const body =
      fixture.slice(0, start) +
      injected +
      'function E(tag,attrs,children){return nativeE(tag,attrs||{},children)}' +
      fixture.slice(end);
    await p.route(origin + '/client.js', (r) =>
      r.fulfill({ body, contentType: 'text/javascript' })
    );
    console.log('Using cached LuCI DOM');
  }
  const loc = (s) => p.locator(s).first();
  const click = (s) => loc(s).click();
  const writes = () => p.evaluate(() => window.previewAudit.writes.map((w) => w.action));
  async function ready() {
    await p.waitForFunction(() => window.previewReady || window.previewError);
    assert.equal(await p.evaluate(() => window.previewError || ''), '', p.url());
    await p.waitForFunction(() => document.querySelector('.imok-v3'));
    await p.evaluate(
      () => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r())))
    );
  }
  async function visit(url) {
    await p.goto(base + url);
    await ready();
  }
  async function show(s) {
    await loc(s).waitFor({ state: 'visible' });
  }
  try {
    await visit('cloudflare/endpoint?scenario=slow-save');
    await click('.vp-desk button:text-is("设置入口")');
    const draftMode = loc('.vp-sheet select');
    const draftHours = loc('.vp-sheet select:has(option[value="24"])');
    const applyEntry = () => click('.vp-sheet button:text-is("应用并检测（可能重连）")');
    await draftMode.selectOption('preserve');
    await applyEntry();
    await p.waitForFunction(() => window.completeSave);
    await draftMode.selectOption('smart');
    await draftHours.selectOption('72');
    await p.evaluate(() => window.completeSave());
    await p.waitForFunction(() => !document.querySelector('.imok-entry-apply button').disabled);
    assert.equal(await draftMode.inputValue(), 'smart');
    assert.equal(await draftHours.inputValue(), '72');
    assert.equal(await p.evaluate(() => window.previewAudit.endpointInput.mode), 'preserve');
    await applyEntry();
    await p.waitForFunction(() => window.previewAudit.endpointInput.recovery);
    assert.deepEqual(await p.evaluate(() => window.previewAudit.endpointInput), {
      mode:'auto', recovery:true, address:'', base:'after-save', hours:72, base_hours:24
    });
    for (const [scenario,message] of [['unknown-fixed','暂不能确认'],['empty-fixed','未固定，交给官方客户端'],['other-fixed','162.159.197.1:443']]) {
      await visit('cloudflare/endpoint?scenario='+scenario);
      await show(routes['cloudflare/endpoint']);
      const card = (await loc('.vp-desk').innerText()).split('候选同步')[0];
      assert(card.includes('已保存方式') && card.includes('固定入口') && card.includes(message),card);
      assert(!card.includes('162.159.197.2:443'),card);
    }
    await click('.vp-desk button:text-is("同步候选")');
    await p.waitForFunction(()=>document.querySelector('.vp-desk').innerText.includes('暂不能确认'));
    assert(!(await loc('.vp-desk').innerText()).includes('162.159.197.1:443'));
    await visit('cloudflare/endpoint?scenario=slow-first');
    await click('.vp-desk button:text-is("设置入口")');
    await p.waitForFunction(() => window.completeFirst);
    await draftMode.selectOption('custom');
    const custom = loc('.vp-sheet input[placeholder="IPv4:端口"]');
    await custom.fill('162.159.197.2:8443');
    await draftHours.selectOption('12');
    await p.evaluate(() => window.completeFirst());
    await applyEntry();
    await p.waitForFunction(() => window.previewAudit.endpointInput);
    assert.deepEqual(await p.evaluate(() => window.previewAudit.endpointInput), {
      mode:'manual', recovery:false, address:'162.159.197.2:8443', base:'preview-tag', hours:12, base_hours:24
    });
    await visit('cloudflare/endpoint?scenario=read-failure');
    await click('.vp-desk button:text-is("设置入口")');
    assert(await loc('.imok-entry-apply button').isDisabled());
    assert(await loc('.vp-sheet button:text-is("只保存同步间隔（不重连）")').isDisabled());
    assert.deepEqual(await writes(), []);
    await visit('cloudflare/endpoint?scenario=saved-offline');
    await click('.vp-desk button:text-is("设置入口")');
    await draftMode.selectOption('preserve');
    await applyEntry();
    await show('.vp-sheet :text("设置已保存，状态刷新失败")');
    assert.equal(await p.evaluate(()=>window.previewAudit.calls.filter(c=>c.action==='endpoint-save').length),1);
    await p.keyboard.press('Escape');
    await p.waitForFunction(()=>document.querySelector('.vp-desk').innerText.split('候选同步')[0].includes('保留当前'));
    for(const scenario of ['lost','foreign','mismatch','refused','delay','offline']){
      await visit('cloudflare/endpoint?scenario=receipt-'+scenario);
      await click('.vp-desk button:text-is("设置入口")');
      await draftMode.selectOption('preserve');
      await applyEntry();
      if(scenario==='delay'){
        await p.waitForFunction(()=>window.completeSave);
        await draftMode.selectOption('smart');
        await draftHours.selectOption('72');
        await p.evaluate(()=>window.completeSave());
      }
      const idle=()=>p.waitForFunction(()=>!document.querySelector('.imok-entry-apply button').disabled);
      await idle();
      const result=()=>loc('.imok-entry-result').textContent();
      if(scenario==='offline'){
        assert.match(await result(),/未确认/);
        await p.evaluate(()=>{window.readAgain=true});
        await click('.vp-sheet button:text-is("读取当前设置 / 应用结果")');
        await idle();
      }
      assert.equal(await p.evaluate(()=>window.previewAudit.calls.filter(c=>c.action==='endpoint-save').length),1);
      if(scenario==='refused')assert.match(await result(),/模拟拒绝写入/);
      else if(['foreign','mismatch'].includes(scenario)){
        assert.match(await result(),/未确认/);
        assert.equal(await draftMode.inputValue(),'preserve');
        await applyEntry();
        await idle();
        assert.equal(await p.evaluate(()=>window.previewAudit.endpointInput.base),'preview-tag');
      }else{
        assert.match(await result(),/设置已保存，等待/);
        if(scenario==='delay'){
          assert.equal(await draftMode.inputValue(),'smart');
          assert.equal(await draftHours.inputValue(),'72');
        }else await draftMode.selectOption('smart');
        await applyEntry();
        await idle();
        const payload=await p.evaluate(()=>window.previewAudit.endpointInput);
        assert.equal(payload.base,'after-save');
        assert(payload.recovery);
        if(scenario==='delay')assert.equal(payload.hours,72);
      }
    }
    console.log('5.5.1 receipt loss, late draft, manual reread, conflict and refusal passed');
    await visit('cloudflare/devices?scenario=edit-device');
    await p.getByRole('button',{name:'管理策略'}).click();
    await loc('#widget-mode').selectOption('direct');
    await click('.vp-sheet > .vp-actions .primary');
    await click('.v3-modal .cbi-button-apply');
    await p.waitForFunction(()=>window.previewAudit.writes.some(w=>w.action==='settings-write'));
    const [original,changed] = await p.evaluate(()=>window.previewAudit.writes.find(w=>w.action==='settings-write').edits.demo);
    assert.equal(original.mac,'02:00:00:00:00:01');
    assert.equal(original.ip,'192.168.50.10');
    assert.equal(original.mode,'bypass_cn');
    assert.deepEqual(changed,{...original,mode:'direct'});
    console.log('5.5 delayed save, resubmission, observed override and device binding passed');
    for(const [mode,message] of [['quality-failed','本轮已测'],['quality-busy','已有测量任务']]){
      await visit('cloudflare/endpoint?scenario='+mode);
      await show(routes['cloudflare/endpoint']);
      const status=await loc('.vp-desk').innerText();
      assert(status.includes(message),status);
      if(mode==='quality-failed')assert(status.includes('0/3') && !status.includes('已过期'));
      assert.deepEqual(await writes(),[]);
    }
    await click('.vp-desk button:text-is("恢复进度")');
    await click('.vp-sheet button:text-is("启用 5.0 调度")');
    await show('.vp-sheet :text("已选择 5.0 调度")');
    await show('.vp-sheet :text("5.0 调度已生效")');
    await p.keyboard.press('Escape');
    await visit('cloudflare/endpoint');
    await click('.vp-desk button:text-is("恢复进度")');
    await click('.vp-sheet button:text-is("启用 5.0 调度")');
    await show('.vp-sheet :text("5.0 调度已生效")');
    await p.keyboard.press('Escape');
    await click('.vp-desk button:text-is("恢复进度")');
    await show('.vp-sheet :text("5.0 调度已生效")');
    await click('.vp-sheet button:text-is("改为只读对照")');
    await show('.vp-sheet :text("只读对照已生效")');
    console.log('5.1 coordinator confirmation and reopen passed');
    await p.keyboard.press('Escape');
    await visit('cloudflare/devices');
    await click('.vp-desk button:text-is("为什么这样分流")');
    await loc('.vp-sheet input[aria-label="设备 IPv4"]').fill('192.168.50.10');
    await loc('.vp-sheet input[aria-label="域名或目标 IP"]').fill('app.example.org');
    await click('.vp-sheet button:text-is("查看分流依据")');
    await show('.vp-sheet :text("直连与代理域名有重叠")');
    assert((await loc('.vp-sheet').innerText()).includes('自定义直连域名 → 自定义代理域名'));
    await p.keyboard.press('Escape');
    await visit('backup');
    await click('.vp-desk button:text-is("选择文件")');
    const chooseDoc=async doc=>loc('.vp-sheet input[type=file]').setInputFiles({name:'test.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify(doc))});
    await chooseDoc({format:'routepilot-masque-v3',sections:[{'.name':'main','.type':'main',scope:'bad'}]});
    await show('.vp-sheet :text("无法导入")');
    assert(await loc('.vp-sheet button:text-is("确认替换设置并关闭接管")').isDisabled());
    await chooseDoc({format:'routepilot-personal-v1',revision:'sample',rules:Object.fromEntries(['china','china_domains','gfw','whitelist'].map(k=>[k,{added:[],excluded:k==='gfw'?['sample.net']:[]}]))});
    await show('.vp-sheet :text("个人规则条数")');
    assert(await loc('.vp-sheet button:text-is("确认导入个人规则")').isDisabled());
    await loc('.vp-sheet select[aria-label="个人规则导入方式"]').selectOption('replace');
    assert(!(await loc('.vp-sheet button:text-is("确认导入个人规则")').isDisabled()));
    assert((await loc('.vp-sheet').innerText()).includes('−1'));
    await click('.vp-sheet button:text-is("取消导入")');
    assert.deepEqual(await writes(),[]);
    await p.keyboard.press('Escape');
    console.log('5.0 recovery, failures, policy explanation and migration passed');
    // Assert the rendered values, not just that the forms are clickable.
    for (const scenario of [
      'runtime-missing',
      'runtime-ready',
      'runtime-download-failed',
      'running',
      'runtime-update',
      'runtime-recovery',
      'runtime-unsupported'
    ]) {
      await visit('runtime?scenario=' + scenario);
      const details = await p
        .locator('.imok-runtime-grid .imok-runtime-facts dd')
        .allTextContents();
      const summary = await p.locator('.vp-desk .vp-meters b').allTextContents();
      assert.deepEqual(summary.slice(0, 2), details.slice(0, 2), scenario);
      if (['runtime-missing', 'runtime-ready', 'runtime-download-failed'].includes(scenario))
        assert.deepEqual(summary.slice(0, 2), ['尚未安装', '尚未取得有效结果']);
      assert.deepEqual(await writes(), []);
    }
    for (const scenario of ['staged-preserve', 'staged-preserve-empty', 'staged-preserve-fixed']) {
      await visit('cloudflare/endpoint?scenario=' + scenario);
      const openEndpoint = () => click('.vp-desk button:text-is("设置入口")');
      await openEndpoint();
      const mode = loc('.vp-sheet select');
      assert.equal(await mode.inputValue(), 'preserve');
      await p.keyboard.press('Escape');
      assert.deepEqual(await writes(), []);
      await openEndpoint();
      await click('.vp-sheet button:text-is("应用并检测（可能重连）")');
      await p.waitForFunction(() => window.previewAudit.endpointInput);
      assert.deepEqual(await p.evaluate(() => window.previewAudit.endpointInput), {
        mode: 'preserve',
        address: '',
        base: 'preview-tag',
        recovery: false
      });
      assert.equal(await mode.inputValue(), 'preserve');
      assert(!(await loc('.vp-desk').textContent()).includes('保留当前（待确认）'));
    }
    for (const scenario of [
      'yesterday',
      'manual-newer',
      'auto-newer',
      'changed-list',
      'other-line',
      'other-entry',
      'legacy',
      'expired',
      'auto-old-line'
    ]) {
      await visit('cloudflare/endpoint?scenario=scores-' + scenario);
      const desk = await loc('.vp-desk').innerText();
      assert(!desk.includes('162.159.197.1:443'), scenario);
      if (scenario === 'expired') {
        assert(
          desk.includes('未测量') && !desk.includes('99 ms') && !desk.includes('20 ms'),
          scenario
        );
      } else {
        const manual = ['manual-newer', 'auto-old-line'].includes(scenario);
        assert(desk.includes(manual ? '99 ms' : '20 ms'), scenario + ' ' + desk);
        assert(!desk.includes(manual ? '20 ms' : '99 ms'), scenario);
        assert(desk.includes(manual ? '手动测量' : '自动测量'), scenario);
      }
      assert.deepEqual(await writes(), []);
    }
    console.log('4.0.0-8 runtime facts, preserve payload and measurement freshness passed');
    // Wait for an actual replacement, so the polling case cannot pass on an idle fixture.
    const afterPoll = async () => {
      const before = await loc('.vp-sheet').elementHandle();
      await p.waitForFunction((node) => !node.isConnected, before, { timeout: 5400 });
      await show('.vp-sheet');
    };
    for (const width of [1440, 320]) {
      await p.setViewportSize({ width, height: 680 });
      await visit('runtime?scenario=runtime-missing');
      await click('.vp-desk button:text-is("离线安装")');
      await click('.vp-sheet button:text-is("上传运行环境包")');
      await loc('dialog[open] input[type=file]').setInputFiles({
        name: 'synthetic.tgz',
        mimeType: 'application/gzip',
        buffer: Buffer.alloc(1024)
      });
      await click('dialog[open] button:text-is("上传文件")');
      const sha = '.vp-sheet.imok-runtime-offline input[type=text]';
      await show(sha + ':focus');
      assert.match(await loc('body').innerText(), /运行环境包已上传/);
      assert.equal(await p.locator('.vp-sheet').count(), 1);
      await visit('runtime?scenario=runtime-installing');
      await click('.vp-desk button:text-is("安装详情")');
      await click('.vp-sheet details summary');
      await afterPoll();
      assert(await loc('.vp-sheet.imok-runtime-setup details[open]').isVisible());
      await p.keyboard.press('Escape');
      await visit('runtime?scenario=runtime-checking#imok-rollback');
      await show('.vp-sheet.imok-runtime-history');
      await afterPoll();
      await p.keyboard.press('Escape');
      await p.waitForTimeout(2250);
      assert.equal(await p.locator('.vp-sheet').count(), 0);
      await visit('runtime?scenario=runtime-checking');
      await click('.vp-desk button:text-is("离线安装")');
      await loc(sha).fill('a'.repeat(32));
      await loc(sha).evaluate((el) => el.setSelectionRange(2, 6));
      const offset = await loc('.vp-sheet').evaluate((el) => {
        el.scrollTop = 50;
        return el.scrollTop;
      });
      await afterPoll();
      assert.equal(await loc(sha).inputValue(), 'a'.repeat(32));
      assert.deepEqual(
        await loc(sha).evaluate((el) => [
          el === document.activeElement,
          el.selectionStart,
          el.selectionEnd
        ]),
        [true, 2, 6]
      );
      assert.equal(await loc('.vp-sheet').evaluate((el) => el.scrollTop), offset);
      await p.keyboard.press('Escape');
      await click('.vp-desk button:text-is("版本检查详情")');
      await afterPoll();
      assert.match(await loc('.vp-sheet').innerText(), /版本检查详情/);
      await p.keyboard.press('Escape');
      await click('.vp-desk button:text-is("调整频率")');
      await loc('.vp-sheet select').selectOption('72');
      await afterPoll();
      assert.equal(await loc('.vp-sheet select').inputValue(), '72');
      await p.keyboard.press('Escape');
      await p.waitForTimeout(2250);
      assert.equal(await p.locator('.vp-sheet').count(), 0);
      assert.deepEqual(await writes(), []);
    }
    for (const [scenario, label] of [
      ['staged-auto', '官方自动'],
      ['staged-manual', '固定入口'],
      ['staged-preserve', '保留当前']
    ]) {
      await visit('cloudflare/endpoint?scenario=' + scenario);
      assert((await loc('.vp-desk').innerText()).includes(label + '（待确认）'));
    }
    for (const [transport, label] of [
      ['tls', 'TLS'],
      ['tls_tcp', 'TLS'],
      ['quic', 'QUIC'],
      ['tcp', 'TCP']
    ]) {
      await visit('cloudflare/endpoint?scenario=quality-' + transport);
      assert((await loc('.vp-desk').innerText()).includes(label + ' · 3/3'));
    }
    for (const [scenario, expected] of [
      ['older', '当前后台版本 4.0.0-6'],
      ['legacy', '后台未报告版本'],
      ['stale', ''],
      ['running', '']
    ]) {
      await visit('overview?scenario=' + scenario);
      assert.equal(await loc('.vp-version').isVisible(), !!expected, scenario);
      if (expected) {
        const warning = await loc('.vp-version').innerText();
        assert(warning.includes(expected));
        assert.match(warning, /重启 imOK 插件.*无需重启路由器/);
      }
      assert.deepEqual(await writes(), []);
    }
    console.log('V3 upload, poll, staged modes, transport and backend versions passed');

    // Exercise the actual V3 actions and the original dialogs, with a synthetic backend.
    for (const width of [1440, 320]) {
      await p.setViewportSize({ width, height: 900 });
      for (const scenario of [
        'runtime-missing',
        'runtime-download-failed',
        'runtime-ready',
        'running'
      ]) {
        await visit('runtime?scenario=' + scenario);
        for (const [label, content] of [
          ['离线安装', '上传运行环境包'],
          ['管理与回滚', '使用此副本回滚'],
          ['查看说明', '软件源说明']
        ]) {
          await click('.vp-desk button:text-is("' + label + '")');
          assert((await loc('.vp-sheet').innerText()).includes(content));
          await p.keyboard.press('Escape');
        }
        assert.deepEqual(await writes(), []);
        if (scenario === 'running') {
          assert.equal(await p.locator('.vp-desk button:text-is("安装详情")').count(), 0);
          continue;
        }
        const action = scenario === 'runtime-ready' ? '确认安装到路由器' : '自动下载并安装 WARP';
        await click('.vp-desk button:text-is("' + action + '")');
        await show('dialog[open]');
        assert.match(await loc('dialog[open]').innerText(), /确认.*安装/);
        if (scenario !== 'runtime-ready') assert.deepEqual(await writes(), []);
      }
      await visit('runtime?scenario=runtime-missing#imok-rollback');
      await show('.vp-sheet.imok-runtime-history');
      await visit('rules/overview');
      assert(!(await loc('.vp-candidate').isVisible()));
      await visit('rules/overview?scenario=candidate');
      await show('.vp-candidate');
      assert.match(await loc('.vp-candidate').innerText(), /100 → 5/);
      assert(await p.evaluate(() => document.body.scrollWidth <= innerWidth));
      await click('.vp-candidate button');
      await show('dialog[open]');
      assert.match(await loc('dialog[open]').innerText(), /确认应用异常候选/);
      assert.deepEqual(await writes(), []);
    }
    await p.setViewportSize({ width: 1440, height: 900 });
    for (const [scenario, label] of [
      ['running', '阻断 IPv6'],
      ['ipv6-proxy', '代理 IPv6'],
      ['ipv6-direct', '允许 IPv6 直连']
    ]) {
      for (const url of [
        'cloudflare/routing?scenario=' + scenario + '#imok-scope',
        'cloudflare/dns?scenario=' + scenario,
        'cloudflare/routing?scenario=' + scenario + '#imok-ipv6'
      ]) {
        await visit(url);
        assert((await loc('.vp-desk').innerText()).includes(label), url);
      }
    }
    await visit('cloudflare/routing?scenario=ipv6-proxy#imok-ipv6');
    await click('.vp-desk button:text-is("修改策略")');
    await loc('#widget-ipv6_mode').selectOption('block');
    await click('.vp-sheet > .vp-actions .primary');
    await click('.v3-modal .cbi-button-apply');
    await p.waitForFunction(() => window.previewAudit.writes.some(w=>w.action==='settings-write'));
    await p.waitForFunction(() =>
      document.querySelector('.vp-desk').innerText.includes('阻断 IPv6')
    );
    assert.deepEqual(await writes(), ['fs.write', 'form.save', 'fs.write', 'settings-write']);
    await p.waitForFunction(()=>window.previewAudit.calls.some(c=>c.action==='settings-finish'));
    assert.deepEqual(await p.evaluate(()=>window.previewAudit.calls.map(c=>c.action).filter(a=>['settings-begin','settings-prepare','settings-write','settings-finish'].includes(a))),['settings-begin','settings-prepare','settings-write','settings-finish']);
    console.log('5.3 configuration writer lifecycle passed');
    assert.match(await p.evaluate(()=>window.previewAudit.writes[0].path),/requests\/rules-input-[a-f0-9]{32}\.json$/);
    assert(await p.evaluate(()=>window.previewAudit.calls.some(c=>c.action==='settings-check')));
    for (const [scenario, notice] of [['cancel-restored','原入口设置已恢复'],['cancel-before','入口操作已取消']]) {
      await visit('cloudflare/endpoint?scenario=' + scenario);
      await show('text=' + notice);
      assert.doesNotMatch(await loc('.vp-desk').innerText(), /当前连接未改变|已重新连接/);
    }
    console.log('5.3 cancellation messages passed');
    await visit('cloudflare/account?scenario=smart');
    assert.match(await loc('.vp-desk').innerText(), /智能优选 · 固定入口 · 162\.159\.197\.2:443/);
    await visit('cloudflare/account');
    assert.match(await loc('.vp-desk').innerText(), /官方自动/);
    await visit('cloudflare/endpoint?scenario=staged');
    assert.match(await loc('.vp-desk').innerText(), /智能优选（待确认）/);
    assert.match(await loc('.vp-desk').innerText(), /导入的智能优选尚未启用/);
    await click('.vp-desk button:text-is("设置入口")');
    assert.equal(await loc('.rp-endpoint-card select').inputValue(), 'smart');
    assert.deepEqual(await writes(), []);
    console.log(
      'V3 install, rollback, rule review, IPv6, saved summaries and endpoint staging passed'
    );
    let checked = 0;
    for (const width of [1440, 768, 390, 320]) {
      await p.setViewportSize({ width, height: 900 });
      for (const theme of ['light', 'dark']) {
        await visit('overview');
        await p.evaluate((mode) => sessionStorage.setItem('imok.appearance', mode), theme);
        for (const [url, sel] of Object.entries(routes)) {
          await visit(url);
          const state = await p.evaluate(() => {
            const root = document.querySelector('.imok-v3');
            const links = [...root.querySelectorAll('.v3-primary .v3-link')];
            return [
              root.dataset.v3Theme,
              links.filter((a) => a.innerText.trim()).length,
              links.filter((a) => a.hasAttribute('aria-current')).length,
              Math.max(
                0,
                root.scrollWidth - root.clientWidth,
                document.body.scrollWidth - innerWidth
              ),
              !!document.querySelector('.imok-v3 .v3-footer')
            ];
          });
          if (String(state) !== String([theme, 6, 1, 0, true]) || !(await loc(sel).isVisible()))
            errors.push({
              width,
              theme,
              url,
              state,
              missing: !(await loc(sel).isVisible()) ? sel : null
            });
          checked++;
        }
      }
      console.log('layout', width, checked, errors.length, JSON.stringify(errors.slice(-3)));
    }
    await p.setViewportSize({ width: 1280, height: 900 });
    await visit('overview');
    await click('.v3-tools button');
    assert.equal(await loc('.imok-v3').getAttribute('data-v3-theme'), 'light');
    await click('.v3-footer button');
    assert.equal(await p.locator('.v3-entry').count(), 36);
    await loc('.v3-modal input').fill('DNS');
    assert.equal(await p.locator('.v3-entry:visible').count(), 1);
    await click('.v3-modal button');
    for (let i = 0; i < 36; i++) {
      await click('.v3-footer button');
      const entry = p.locator('.v3-entry').nth(i);
      const dest = await entry.evaluate((a) => a.href);
      assert(dest.startsWith(base));
      await entry.click();
      await p.waitForURL(dest);
      await ready();
      const url = dest.slice(base.length);
      const sel =
        url === 'overview#imok-guard-history'
          ? '#imok-guard-history input'
          : routes[url] || routes[url.split('#')[0]];
      if (sel) await show(sel);
      if (url.includes('#imok-worker-'))
        await show(url.slice(url.indexOf('#')) + '[data-current="true"]');
      if (await loc('.vp-sheet').count()) await click('.vp-sheet > .vp-heading button');
    }
    console.log('catalog', 36);
    for (const width of [1440, 768, 390, 320]) {
      await p.setViewportSize({ width, height: width === 320 ? 568 : 850 });
      await visit('overview');
      await click('.v3-metrics summary');
      const metrics = await p
        .locator('.v3-metrics dl')
        .evaluateAll((lists) =>
          lists.map((dl) =>
            Array.from(dl.querySelectorAll('dt,dd'), (n) =>
              Math.round(n.getBoundingClientRect().left)
            )
          )
        );
      assert.equal(metrics.length, 2);
      assert.equal(metrics[0].length, 12);
      for (const i of [0, 2, 4, 6, 8, 10]) assert.equal(metrics[0][i], metrics[1][i]);
      await visit('cloudflare/account');
      await click('.vp-desk button:text-is("账户管理")');
      await click('.rp-account-setup:not([open]) > summary');
      const steps = await p
        .locator('.vp-sheet section.rp-guide-step')
        .evaluateAll((items) => items.map((n) => n.getBoundingClientRect().top));
      assert(steps.length === 3 && steps[0] < steps[1] && steps[1] < steps[2]);
      await click('.vp-sheet [data-step=auth] summary');
      const fits = () =>
        loc('.vp-sheet').evaluate(
          (n) => n.scrollWidth <= n.clientWidth && n.getBoundingClientRect().bottom <= innerHeight
        );
      assert(await fits());
      await p.keyboard.press('Escape');
      assert.equal(await loc('.vp-sheet').count(), 0);
      await visit('rules/sources');
      await click('.vp-desk button:text-is("编辑来源")');
      await show('.rp-source-record summary[data-match=yes]');
      const url = 'https://example.com/' + 'long-segment/'.repeat(12) + 'list.txt';
      const input = loc('.vp-sheet .rp-url-input input');
      await input.click();
      await input.fill(url);
      await p.keyboard.press('Tab');
      assert.equal(await loc('.vp-sheet .rp-url-preview').innerText(), url);
      await click('.vp-sheet .rp-source-record summary[data-match=no]');
      assert(await fits());
      await click('.vp-sheet .vp-dismiss');
      await click('.vp-desk button:text-is("编辑来源")');
      assert.equal(await input.inputValue(), url);
      await click('.vp-sheet > .vp-actions button:first-child');
      assert.deepEqual(await writes(), []);
    }
    console.log('traffic, account steps and subscription dialogs passed');
    await p.setViewportSize({ width: 1280, height: 900 });
    await visit('overview');
    await click('.v3-foot button.v3-text');
    await show('.v3-modal .imok-overview-facts');
    await click('.v3-modal a');
    await show(routes['overview#imok-check']);
    assert.equal(await loc('dialog[open]').count(), 0);
    await click('.v3-primary a:first-child');
    await click('.v3-trend button:last-child');
    assert.equal(await p.locator('.v3-plot rect').count(), 30);
    await click('.v3-probe');
    await show(routes['overview#imok-network-diagnostics']);
    await p.getByRole('button', { name: '检查明细', exact: true }).click();
    await show('.imok-web-tests');
    await p.keyboard.press('Escape');
    assert(await p.evaluate(() => window.previewAudit.calls.some((x) => x.action === 'test')));
    await click('.v3-sub a:nth-child(3)');
    await show(routes['overview#imok-speed']);
    await p.getByRole('button', { name: '线路测速', exact: true }).click();
    await show('.v3-speed-panel');
    await p.keyboard.press('Escape');
    await click('.v3-primary a:first-child');
    await show('#imok-power');
    await click('#imok-power');
    await click('.v3-modal .right button:first-child');
    assert.deepEqual(await writes(), []);
    await click('#imok-power');
    await click('.v3-modal .cbi-button-apply');
    assert.deepEqual(await writes(), ['disable']);
    await p.waitForSelector('#imok-power[aria-checked=false]');
    await visit('overview?scenario=permission');
    await click('#imok-power');
    await click('.v3-modal .cbi-button-apply');
    await show('#imok-power[aria-checked=true]');
    await show('text=模拟权限不足');
    console.log('switch, diagnostics and status passed');
    for (const mode of ['running', 'permission', 'pending', 'lost-reply']) {
      await visit('cloudflare/dns?scenario=' + mode);
      await p.getByRole('button', { name: '修改 DNS' }).click();
      const field = loc('#widget-dns_domestic');
      await field.fill('192.0.2.3');
      await click('.vp-sheet > .vp-actions .primary');
      await show('.v3-modal');
      assert(!(await loc('.v3-modal').innerText()).includes('192.0.2.3'));
      await click('.v3-modal button:first-child');
      assert.deepEqual(await writes(), []);
      assert.equal(await field.inputValue(), '192.0.2.3');
      await click('.cbi-page-actions .cbi-button-apply');
      await click('.v3-modal .cbi-button-apply');
      await p.waitForFunction(() => window.previewAudit.writes.some(w=>w.action==='settings-write'));
      assert.deepEqual(await writes(), ['form.save', 'fs.write', 'settings-write']);
      assert(
        (await p.evaluate(() => window.previewAudit.writes[0].fields)).includes('dns_domestic')
      );
      assert.equal(await p.evaluate(()=>window.previewAudit.writes.at(-1).edits.main[1].dns_domestic),'192.0.2.3');
      assert(!(await writes()).includes('uci.commit'));
      await p.waitForTimeout(2200);
      const result = await loc('dialog[open]').innerText();
      console.log('save', mode, result.slice(0, 100));
      if (mode === 'permission') assert.match(result, /模拟权限不足/);
      if (mode === 'pending') assert.doesNotMatch(result, /已应用|已生效/);
      if (mode === 'lost-reply') assert.equal(await p.evaluate(()=>window.previewAudit.calls.filter(c=>c.action==='settings-result').length),1);
      if (mode === 'running' || mode === 'lost-reply') assert.match(result, /应用成功|已应用|已生效|已确认/);
    }
    for (const url of [
      'cloudflare/account',
      'cloudflare/devices',
      'cloudflare/routing',
      'rules/custom',
      'rules/sources'
    ]) {
      await visit(url);
      await click('.cbi-page-actions .cbi-button-apply');
      await click('.v3-modal .cbi-button-apply');
      await p.waitForFunction(() => window.previewAudit.writes.some(w=>w.action==='settings-write'));
      const draft = ['cloudflare/routing','cloudflare/devices'].includes(url);
      assert.deepEqual(await writes(), [...(draft?['fs.write']:[]), 'form.save', 'fs.write', 'settings-write'], url);
      if (draft) {
        assert.match(await p.evaluate(()=>window.previewAudit.writes[0].path),/requests\/rules-input-[a-f0-9]{32}\.json$/);
        assert(await p.evaluate(()=>window.previewAudit.calls.some(c=>c.action==='settings-check')));
      }
    }
    await visit('cloudflare/dns');
    await p.getByRole('button', { name: '修改 DNS' }).click();
    await loc('#widget-dns_domestic').fill('192.0.2.12');
    await p.keyboard.press('Escape');
    await click('.v3-groups a:nth-child(2)');
    await show('.v3-boot[open]');
    assert.equal(await loc('#widget-dns_domestic').inputValue(), '192.0.2.12');
    assert.deepEqual(await writes(), []);
    assert.equal(
      await p.evaluate(() => window.dispatchEvent(new Event('beforeunload', { cancelable: true }))),
      false
    );
    await visit('cloudflare/devices');
    await loc('.vp-search input').fill('no matches');
    assert.equal(await loc('.vp-desk .vp-tr').isVisible(), false);
    await loc('.vp-search input').fill('示例');
    await show('.vp-desk .vp-tr');
    await p.getByRole('button', { name: '管理策略' }).click();
    await loc('.v3-device-tools input').fill('no matches');
    assert.equal(await loc('.cbi-section-table-row').isVisible(), false);
    await loc('.v3-device-tools input').fill('示例');
    await show('.cbi-section-table-row');
    await click('.v3-device-tools button');
    await show('text=模拟流量卸载检查通过');
    assert.deepEqual(await writes(), []);
    await visit('clients');
    await p.getByRole('button', { name: '管理', exact: true }).first().click();
    await p.getByRole('button', { name: '注册信息', exact: true }).click();
    await show('.imok-client-detail');
    await p.keyboard.press('Escape');
    await click('.vp-desk > .vp-btn');
    await show('.vp-tr');
    assert.equal(await loc('.imok-client-detail').isVisible(), false);
    // Only loopback fixtures ever submit these actions. Native confirmation
    // must still own the selected identity and require the exact client name.
    const danger = loc('.vp-desk button.vp-danger');
    const confirmName = loc('dialog[open] .imok-client-field input');
    const confirmAction = loc('dialog[open] button.cbi-button-negative');
    for (const width of [1280, 390]) {
      await p.setViewportSize({ width, height: 850 });
      await visit('clients');
      await click('.vp-desk button:text-is("我的 iPhone")');
      await show('.vp-desk button:text-is("撤销此客户端注册")');
      assert.equal(await p.locator('.vp-desk button:text-is("删除本地记录")').count(), 0);
      await danger.click();
      await confirmName.fill('错误名称');
      await confirmAction.click();
      await show('dialog[open] .imok-client-error');
      await click('dialog[open] button:text-is("取消")');
      assert.deepEqual(await writes(), []);
      await danger.click();
      await confirmName.fill('我的 iPhone');
      await confirmAction.click();
      await show('.vp-desk button:text-is("删除本地记录")');
      assert.deepEqual(await writes(), ['fs.write', 'client-revoke']);
      await danger.click();
      await confirmName.fill('我的 iPhone');
      await confirmAction.click();
      await show('.vp-desk button:text-is("备用平板")');
      assert.equal(await p.locator('.vp-desk button:text-is("我的 iPhone")').count(), 0);
      await click('.vp-desk button:text-is("备用平板")');
      assert.equal(await p.locator('.vp-desk b:text-is("撤销与删除")').count(), 1);
      assert.equal(await danger.innerText(), '删除本地记录');
      await danger.click();
      await confirmName.fill('备用平板');
      await confirmAction.click();
      await show('.vp-desk .vp-note');
      assert.deepEqual(await writes(), [
        'fs.write',
        'client-revoke',
        'fs.write',
        'client-delete',
        'fs.write',
        'client-delete'
      ]);
      assert.equal(await p.locator('.vp-desk .vp-tr').count(), 0);
    }
    await visit('clients?scenario=subscription');
    await click('.vp-desk button:text-is("我的 iPhone")');
    await danger.click();
    await confirmName.fill('我的 iPhone');
    await confirmAction.click();
    await show('.vp-danger:text-is("停止私密订阅")');
    assert.equal(await p.locator('.vp-desk button:text-is("删除本地记录")').count(), 0);
    await danger.click();
    await confirmName.fill('我的 iPhone');
    await confirmAction.click();
    await show('.vp-danger:text-is("删除本地记录")');
    assert.deepEqual(await writes(), [
      'fs.write',
      'client-revoke',
      'fs.write',
      'client-stop_subscription'
    ]);
    await visit('clients?scenario=permission');
    await click('.vp-desk button:text-is("我的 iPhone")');
    await danger.click();
    await confirmName.fill('我的 iPhone');
    await confirmAction.click();
    await show('dialog[open] .imok-client-error');
    assert.match(await loc('dialog[open] .imok-client-error').innerText(), /模拟权限不足/);
    await click('dialog[open] button:text-is("取消")');
    await show('.vp-danger:text-is("撤销此客户端注册")');
    assert.equal(await p.locator('.vp-desk button:text-is("删除本地记录")').count(), 0);
    console.log('client revoke, exact name, cancellation and deletion passed');
    await p.setViewportSize({ width: 1280, height: 900 });
    await visit('clients?scenario=empty');
    await show('.vp-desk .vp-note');
    for (const mode of [
      'stale',
      'malformed',
      'off',
      'network',
      'error',
      'login',
      'worker',
      'webfail',
      'runtime-missing'
    ]) {
      await visit('overview?scenario=' + mode);
      await show('.v3-state');
      if (mode === 'worker') assert.match(await loc('.v3-path').innerText(), /Workers/);
      assert.deepEqual(await writes(), []);
      if (['malformed', 'network', 'stale', 'off'].includes(mode))
        assert.doesNotMatch(await loc('.v3-foot').innerText(), /192\.0\.2\.1/);
    }
    console.log('devices, clients, faults passed');
    assert.deepEqual(errors, []);
    console.log('PASS', checked, 'layouts');
  } finally {
    if (errors.length) console.error(JSON.stringify(errors.slice(0, 12)));
    await browser.close();
  }
}
run().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
