'use strict';
'require baseclass';

// The controller owns the native fields, requests and result checks. The V3
// summaries read their state and open the same controls in place for editing.
function mount(root, { base, ui, view, uci, feedback, pageShared }) {
  const page = root.dataset.page,
    q = (s, n = root) => n?.querySelector(s),
    all = (s, n = root) => Array.from(n?.querySelectorAll(s) || []);
  const txt = (s, n) => q(s, n)?.textContent.trim() || '';
  const field = (k) => uci.get('routepilot', 'main', k);
  const el = (tag, cls, ...children) =>
    E(
      tag,
      { class: cls },
      children.flat().filter((v) => v != null && v !== false)
    );
  const div = (cls, ...c) => el('div', cls, ...c);
  const act = (title, click, kind = '') =>
    E('button', { type: 'button', class: 'vp-btn ' + kind, click }, [title]);
  const link = (title, path, kind = 'link') =>
    E('a', { class: 'vp-btn ' + kind, href: base + '/' + path }, [title]);
  const controls = (...children) => div('vp-actions', ...children);
  const pill = (value, good) => el('span', 'vp-tag' + (good ? ' positive' : ''), value);
  const note = (s) => div('vp-note', s);
  const row = (title, value, ...actions) =>
    div(
      'vp-row',
      div('vp-copy', el('b', '', title), value ? el('small', '', value) : null),
      controls(...actions)
    );
  const bar = (title, ...actions) => div('vp-heading', el('h3', '', title), controls(...actions));
  const card = (title, content, ...actions) =>
    el('section', 'vp-card', bar(title, ...actions), content);
  const metrics = (...pairs) =>
    div(
      'vp-meters',
      pairs.map(([name, value]) => div('', el('small', '', name), el('b', '', value || '—')))
    );
  const table = (labels, rows) =>
    div(
      'vp-table',
      div(
        'vp-tr vp-th',
        labels.map((t) => div('', t))
      ),
      rows.map((cols) =>
        div(
          'vp-tr',
          cols.map((c, i) => E('div', { 'data-column': labels[i] }, [c]))
        )
      )
    );
  const desk = div('vp-desk');
  const main = q('.rp-page-content');
  if (!main) return;
  root.insertBefore(desk, main);
  let editor,
    release,
    refresh = [];
  function close() {
    if (!editor) return;
    release();
    editor = null;
    sheet = null;
  }
  let sheet;
  function open(title, node, save = false, focus, previousButton) {
    const selector = typeof node === 'string' ? node : null;
    if (selector) node = q(selector);
    if (!node) {
      ui.addNotification(null, E('p', {}, [_('内容正在读取，请稍后重试。')]));
      return;
    }
    close();
    const previous = previousButton || document.activeElement;
    sheet = { title, selector, previous };
    const savedFocus = node.querySelector('.cbi-input-invalid,[aria-invalid="true"]');
    const opened = [];
    for (let a = node; a && a !== root; a = a.parentElement)
      if (a.tagName === 'DETAILS' && !a.open) {
        a.open = true;
        opened.push(a);
      }
    const dismiss = act('', close, 'vp-dismiss');
    dismiss.setAttribute('aria-label', _('关闭'));
    dismiss.title = _('关闭');
    const heading = bar(title, dismiss);
    const footer = controls(act(_('返回'), close));
    const saveButton = root.parentElement?.querySelector('.cbi-page-actions .cbi-button-apply');
    if (save && saveButton && view.handleSaveApply) {
      const submit = act(
        _('保存并应用'),
        () => {
          if (saveButton.disabled) return;
          close();
          view.handleSaveApply();
        },
        'primary'
      );
      submit.disabled = saveButton.disabled || saveButton.getAttribute('aria-disabled') === 'true';
      footer.append(submit);
    }
    const veil = div('vp-veil');
    root.append(veil);
    veil.addEventListener('click', close);
    const label = node.getAttribute('aria-label'),
      role = node.getAttribute('role'),
      modal = node.getAttribute('aria-modal');
    const oldScroll = node.scrollTop;
    node.classList.add('vp-sheet');
    node.setAttribute('role', 'dialog');
    node.setAttribute('aria-modal', 'true');
    node.setAttribute('aria-label', title);
    if (node.tagName === 'DETAILS') node.querySelector('summary').after(heading);
    else node.prepend(heading);
    node.append(footer);
    editor = node;
    root.classList.add('vp-editing');
    const key = (e) => {
      if (document.querySelector('.modal-overlay-active,dialog[open]')) return;
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
      }
      if (e.key !== 'Tab') return;
      const list = all(
        'a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex="0"]',
        node
      ).filter((b) => b.getClientRects().length);
      const first = list[0],
        last = list[list.length - 1];
      if (!first) return;
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      }
      if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', key);
    release = () => {
      document.removeEventListener('keydown', key);
      heading.remove();
      footer.remove();
      veil.remove();
      node.classList.remove('vp-sheet');
      if (node.dataset.ephemeral) node.remove();
      root.classList.remove('vp-editing');
      for (const [attr, value] of [
        ['aria-label', label],
        ['role', role],
        ['aria-modal', modal]
      ])
        if (value == null) node.removeAttribute(attr);
        else node.setAttribute(attr, value);
      for (const a of opened) a.open = false;
      node.scrollTop = oldScroll;
      if (previous?.isConnected) previous.focus({ preventScroll: true });
    };
    node.scrollTop = 0;
    q('button', heading).focus({ preventScroll: true });
    if (savedFocus) savedFocus.focus();
    else if (focus)
      requestAnimationFrame(() => {
        if (editor === node) q(focus, node)?.scrollIntoView({ block: 'center' });
      });
  }
  const edit = (title, selector, save = false, heading = title, focus, kind = '') =>
    act(title, () => open(heading, selector, save, focus), kind);
  const run = (title, target, kind = '') => {
    const find = () =>
      typeof target === 'function' ? target() : typeof target === 'string' ? q(target) : target;
    const control = act(
      title,
      () => {
        const button = find();
        if (button && !button.disabled) {
          button.click();
          update();
        }
      },
      kind
    );
    function update() {
      const source = find();
      control.disabled = !source || !!source.disabled || !!source.hidden;
    }
    refresh.push(update);
    update();
    return control;
  };
  function watch(fn) {
    const span = el('span', 'vp-value');
    const paint = () => {
      const value = String(fn() || '—');
      if (span.textContent !== value) span.textContent = value;
    };
    refresh.push(paint);
    paint();
    return span;
  }
  const state = () => view.panelState?.() || {};
  const current = () => {
    const v = state().status;
    return feedback.fresh(v, Date.now()) ? v : null;
  };
  const live = () => {
    const v = current();
    return v?.state === 'running' && !v.recovering ? v : null;
  };
  const exit = () => state().exit || _('尚未选择');
  const policy = () => uci.sections('routepilot', 'policy');
  const scope = () => field('scope') === 'lan';
  const ipv6Mode = () =>
    ({ direct: _('允许 IPv6 直连（绕过代理规则）'), proxy: _('代理 IPv6'), block: _('阻断 IPv6') })[
      field('ipv6_mode') || 'block'
    ] || _('待核验');
  const dnsMode = () =>
    ({ custom: _('自定义'), pinned: _('指定服务器') })[field('warp_dns_mode')] || _('自动优选');
  const memory = () =>
    field('warp_memory_recovery') === '0' ? _('已关闭') : _('按内存和持续时间恢复');
  const online = () =>
    live()?.backend === 'worker'
      ? _('备用启用中')
      : live()
        ? live().applied_nonce === state().config?.nonce
          ? _('主线路运行中')
          : _('待核对应用结果')
        : current()?.state === 'disabled'
          ? _('已关闭')
          : _('等待核验');
  const candidates = () => state().endpoint || {};
  function mainLine() {
    const protocol = () =>
      field('warp_protocol') && field('warp_protocol') !== 'auto'
        ? field('warp_protocol').toUpperCase()
        : _('跟随现有设置');
    return [
      card(
        _('WARP 主线路'),
        [
          metrics(
            [_('主线状态'), watch(online)],
            [_('实际协议'), watch(() => (live()?.backend === 'worker' ? null : live()?.protocol))],
            [_('主线出口'), watch(exit)]
          ),
          row(
            _('Cloudflare 团队'),
            watch(() => field('organization') || _('未设置')),
            watch(() => (state().registered ? _('已注册') : _('待核验'))),
            edit(_('账户管理'), '.v3-login')
          ),
          row(
            _('连接协议'),
            watch(
              () => protocol() + ' · ' + (state().warp?.protocol || live()?.protocol || _('待核验'))
            ),
            edit(
              _('对比测速'),
              '.cbi-map > .imok-panel:not(.imok-first-setup)',
              false,
              _('协议对比测速'),
              null,
              'link'
            ),
            edit(_('更换协议'), '.v3-protocol', true)
          ),
          row(
            _('主线入口'),
            watch(() => {
              const status = live();
              if (status?.backend !== 'masque') return _('前往核对已保存的入口');
              if (status.protocol !== 'MASQUE') return _('当前协议不使用 MASQUE 入口');
              const summary = status.endpoint_summary;
              if (!summary) return _('入口待核验');
              const path = summary.address
                ? _('固定入口') + ' · ' + summary.address
                : _('官方自动');
              return summary.smart ? _('智能优选') + ' · ' + path : path;
            }),
            link(_('设置入口  ›'), 'cloudflare/endpoint')
          ),
          row(_('共享出口'), watch(exit), link(_('管理出口  ›'), 'cloudflare/routing'))
        ],
        link(_('连接检查'), 'overview#imok-check', '')
      ),
      card(_('启动与恢复'), [
        row(
          _('WARP 启动解析'),
          watch(() => dnsMode() + ' · ' + _('下次启动生效')),
          link(_('设置'), 'cloudflare/dns#imok-bootstrap', '')
        ),
        row(_('内存保护'), watch(memory), link(_('管理  ›'), 'cloudflare/account#imok-protection')),
        row(
          _('备用线路'),
          watch(() => (live()?.backend === 'worker' ? _('已启用') : _('手动启用 Workers'))),
          link(_('查看备用  ›'), 'cloudflare/workers')
        )
      ])
    ];
  }
  function inspect(title, ...nodes) {
    const sheet = div('imok-panel', ...nodes);
    sheet.dataset.ephemeral = '1';
    main.append(sheet);
    open(title, sheet);
  }
  function coordination() {
    let snapshot = state().endpoint?.coordination || {};
    const supported = /^(?:5\.[1-9]\d*|6\.\d+)\./.test(current()?.supervisor_version || '');
    const names = {
      stop: _('已关闭'),
      hold: _('等待人工核对'),
      restore: _('恢复保存的线路'),
      wan: _('宽带路由不可用'),
      dns: _('正在恢复设备 DNS'),
      memory: _('内存恢复'),
      rebuild: _('重建线路'),
      wait: _('等待其他任务'),
      control: _('控制通道异常'),
      probe: _('安排测量'),
      trial: _('尝试备用入口'),
      reconnect: _('等待原线路恢复'),
      compare: _('线路对比'),
      daily: _('每日重建'),
      healthy: _('正常监测'),
      switching: _('正在切换入口'),
      verified: _('已核实原出口'),
      restored: _('已恢复设置，等待重连'),
      deferred: _('等待恢复窗口')
    };
    const status = el('p', 'rp-help');
    const timeline = div('vp-list');
    let lastEvents,
      timer,
      pending,
      waitingSince,
      serial = 0;
    function historyList(events) {
      const key = JSON.stringify(events);
      if (key === lastEvents) return;
      lastEvents = key;
      timeline.replaceChildren(
        events.length
          ? table(
              [_('时间'), _('判断'), _('执行方式')],
              events
                .slice()
                .reverse()
                .map((e) => [
                  new Date(e.at * 1000).toLocaleTimeString(),
                  (names[e.action] || '—') +
                    (e.baseline && e.baseline !== e.action
                      ? ' · ' + _('原计划') + ' ' + (names[e.baseline] || '—')
                      : ''),
                  e.mode === 'active' ? '5.0' : _('只读对照')
                ])
            )
          : note(_('等待后台记录'))
      );
    }
    const label = () => (snapshot.mode === 'active' ? _('改为只读对照') : _('启用 5.0 调度'));
    const waiting = () =>
      snapshot.mode === 'active'
        ? _('已选择 5.0 调度，等待后台确认')
        : _('已选择只读对照，等待后台确认');
    const change = act(label(), async () => {
      change.disabled = true;
      clearTimeout(timer);
      ++serial;
      try {
        const saved = await view.setCoordination(
          snapshot.mode === 'active' ? 'shadow' : 'active',
          snapshot.mode
        );
        pending = saved.request_id;
        waitingSince = Date.now();
        snapshot = saved;
        status.textContent = waiting();
      } catch (err) {
        status.textContent = err.message;
      }
      if (status.isConnected) timer = setTimeout(refresh, pending ? 650 : 2500);
    });
    async function refresh() {
      if (!status.isConnected) return;
      const ticket = ++serial;
      try {
        const data = await view.readCoordination();
        if (!status.isConnected || ticket !== serial) return;
        snapshot = data;
        const cache = state().endpoint;
        if (cache) cache.coordination = data;
        change.textContent = label();
        historyList(data.events || []);
        if (pending && data.revision !== pending) {
          pending = null;
          status.textContent = _('调度方式已变化，请刷新');
        } else if (data.confirmed) {
          pending = null;
          waitingSince = 0;
          status.textContent = data.mode === 'active' ? _('5.0 调度已生效') : _('只读对照已生效');
        } else {
          waitingSince = waitingSince || Date.now();
          status.textContent =
            Date.now() - waitingSince > 15000 ? _('未确认调度方式，请刷新核对') : waiting();
        }
        change.disabled = false;
      } catch (err) {
        if (!status.isConnected || ticket !== serial) return;
        status.textContent = _('未确认调度方式，请刷新核对');
        change.disabled = true;
      }
      timer = setTimeout(refresh, 2000);
    }
    change.disabled = true;
    historyList(snapshot.events || []);
    inspect(
      _('恢复进度'),
      note(
        _(
          '只读对照仅记录建议，由兼容逻辑执行。启用后由 5.0 协调恢复窗口，不会自动开启智能优选或更换出口。'
        )
      ),
      !supported ? note(_('请先核对常驻后台版本及状态。')) : change,
      status,
      timeline
    );
    if (supported) refresh();
  }
  function explain(p) {
    const input = (title, val) =>
      E('input', { type: 'text', 'aria-label': title, placeholder: title, value: val || '' });
    const source = input(_('设备 IPv4'), p?.ip),
      target = input(_('域名或目标 IP'));
    const proto = E(
      'select',
      { 'aria-label': _('协议') },
      ['TCP', 'UDP'].map((t) => E('option', { value: t }, t))
    );
    const display = div('vp-copy');
    const texts = {
      unmanaged: _('未接管'),
      direct: _('直连'),
      proxy: _('代理'),
      block: _('阻断'),
      unknown: _('需更多信息'),
      domestic: _('国内解析'),
      private: _('本地或保留地址'),
      client: _('客户端直连例外'),
      port: _('需核对目标端口'),
      local6: _('本地 IPv6 需核对系统规则'),
      ipv6: _('IPv6 独立策略'),
      custom_direct_ips: _('自定义直连 IP'),
      custom_proxy_ips: _('自定义代理 IP'),
      direct_set: _('自定义直连域名'),
      proxy_set: _('自定义代理域名'),
      mode_set: _('模式域名名单'),
      china: _('中国 IP'),
      needs_ip: _('需结合解析后的 IPv4 判断'),
      udp: _('备用不支持代理 UDP'),
      global: _('全部代理'),
      gfw: _('仅代理名单内域名'),
      whitelist: _('仅直连名单内域名'),
      bypass_cn: _('国内 IP 直连，其余代理')
    };
    const query = act(
      _('查看分流依据'),
      async () => {
        query.disabled = true;
        const request = {
          source: source.value.trim(),
          target: target.value.trim(),
          protocol: proto.value
        };
        try {
          const v = await view.explainRoute(request);
          display.replaceChildren(
            row(_('查询对象'), [request.source, request.target, request.protocol].join(' · ')),
            row(_('预计路径'), texts[v.path] || '—'),
            row(_('命中顺序'), v.reasons.map((k) => texts[k] || k).join(' → ') || '—'),
            row(_('DNS 解析'), texts[v.dns] || '—'),
            row(_('已保存出口'), v.backend === 'worker' ? 'Workers' : exit()),
            row(_('IPv6 策略'), texts[v.ipv6] || '—'),
            row(_('实际接管'), !v.current ? _('待确认') : v.captured ? _('已接管') : _('未接管')),
            row(
              _('保护状态'),
              !v.protected
                ? _('不适用')
                : v.guard === 'ready'
                  ? _('保护服务已就绪')
                  : _('已设置，待核实')
            ),
            note(
              v.current
                ? _('按已保存规则推演，实际路径需终端验证。')
                : _('当前应用状态未确认，仅预览已保存规则。')
            ),
            ...(v.conflicts
              ? [note(_('直连与代理域名有重叠，直连优先') + ' × ' + v.conflicts)]
              : [])
          );
        } catch (err) {
          display.textContent = err.message;
        } finally {
          query.disabled = false;
        }
      },
      'primary'
    );
    inspect(
      _('为什么这样分流'),
      note(_('只读推演，不发起网站请求。共享 IP、加密 DNS 和地址变化可能影响实际结果。')),
      ...[source, target, proto].map((el) =>
        E('label', { class: 'rp-cloud-field' }, [E('span', {}, el.getAttribute('aria-label')), el])
      ),
      query,
      display
    );
  }
  function entry() {
    const controls = q('.rp-endpoint-card');
    const mode = () => {
      const cfg = candidates().settings;
      if (!cfg) return null;
      const label =
        cfg.staged_recovery || cfg.recovery
          ? _('智能优选')
          : { auto: _('官方自动'), manual: _('固定入口'), preserve: _('保留当前') }[cfg.mode];
      return label ? label + (cfg.staged ? _('（待确认）') : '') : null;
    };
    const hours = () => {
      let n = candidates().settings?.hours;
      return n == null ? '—' : n ? String(n) + ' ' + _('小时') : _('已关闭');
    };
    const box = div('vp-list');
    let key;
    function draw() {
      const v = candidates(),
        quality = controls.imokMeasurement || {};
      const scores = quality.rows || quality.ranked || [];
      const entries = Array.from(
        new Set([...(v.candidates?.entries || []), ...(quality.extra || [])])
      );
      const next = JSON.stringify([
        entries,
        scores,
        quality.transport,
        quality.cooling,
        quality.quic_rows,
        quality.untested,
        quality.fallback,
        v.eligible
      ]);
      if (key === next) return;
      key = next;
      box.replaceChildren(
        entries.length
          ? table(
              [_('入口地址'), _('探测结果'), _('延迟'), _('操作')],
              entries.map((addr) => {
                const tcp = scores.find((v) => v.address === addr);
                const quic = quality.quic_rows?.find((v) => v.address === addr);
                const score = tcp || quic;
                const badges = [];
                if (addr.startsWith('[')) badges.push(_('当前不支持 IPv6 入口'));
                else if (v.eligible && !v.eligible.includes(addr) && !quality.extra?.includes(addr))
                  badges.push(_('不适用于 MASQUE'));
                if (quality.extra?.includes(addr)) badges.push(_('补充候选'));
                if (quality.cooling?.includes(addr)) badges.push(_('冷却中'));
                if (quality.fallback?.includes(addr)) badges.push(_('仅故障备用'));
                if (
                  quality.untested?.includes(addr) &&
                  !addr.endsWith(':443') &&
                  !addr.endsWith(':8443') &&
                  !quality.quic_rows
                )
                  badges.push(_('不支持该端口探测'));
                if (quic && tcp)
                  badges.push('QUIC ' + (quic.attempts - quic.failed) + '/' + quic.attempts);
                if (score && score.failed > 1) badges.push(_('探测失败'));
                const use = act(
                  _('选择'),
                  () => {
                    const [type, selector] = all('select', controls);
                    if (!Array.from(selector.options).some((o) => o.value === addr && !o.disabled))
                      return;
                    type.value = 'candidate';
                    type.dispatchEvent(new Event('change', { bubbles: true }));
                    selector.value = addr;
                    selector.dispatchEvent(new Event('change', { bubbles: true }));
                    open(_('设置入口'), controls);
                  },
                  'link'
                );
                use.disabled = !Array.from(all('select', controls)[1].options).some(
                  (o) => o.value === addr && !o.disabled
                );
                return [
                  addr,
                  [
                    ...badges,
                    score
                      ? ({ quic: 'QUIC', tls: 'TLS', tls_tcp: 'TLS', tcp: 'TCP' }[
                          !tcp && quic ? 'quic' : quality.transport
                        ] || _('未知协议')) +
                        ' · ' +
                        (score.attempts - score.failed) +
                        '/' +
                        score.attempts
                      : _('未测量')
                  ].join(' · '),
                  score?.samples_ms
                    ? E('details', {}, [
                        E('summary', {}, score.median_ms != null ? score.median_ms + ' ms' : '—'),
                        E(
                          'span',
                          {},
                          score.samples_ms.map((n) => (n == null ? '×' : n + ' ms')).join(' · ')
                        )
                      ])
                    : score?.median_ms != null
                      ? score.median_ms + ' ms'
                      : '—',
                  use
                ];
              })
            )
          : note(_('尚无入口候选，请先同步候选。'))
      );
    }
    draw();
    refresh.push(draw);
    const actions = () => all('.rp-summary-actions', controls).at(-1)?.querySelectorAll('button');
    return [
      card(
        _('连接入口'),
        [
          metrics(
            [_('已保存方式'), watch(mode)],
            [
              _('客户端固定入口'),
              watch(() => {
                const v = candidates();
                if (v.override_observed !== true || typeof v.configured_override !== 'string')
                  return _('暂不能确认');
                return v.configured_override || _('未固定，交给官方客户端');
              })
            ],
            [_('候选同步'), watch(hours)]
          ),
          row(
            _('故障自动切换'),
            _('持续异常且满足核验条件时尝试其他入口，保留原出口。'),
            watch(() => (candidates().settings?.recovery ? _('已配置') : _('未启用')))
          ),
          row(
            _('恢复调度'),
            watch(() =>
              candidates().coordination?.mode === 'active'
                ? _('5.0 已选择')
                : candidates().coordination
                  ? _('只读对照')
                  : _('等待后台确认')
            ),
            act(_('恢复进度'), coordination, 'link')
          ),
          row(
            _('同步计划'),
            watch(() => _('从客户端读取候选') + ' · ' + hours()),
            edit(_('调整间隔'), controls, false, _('自动同步'), 'h4')
          ),
          note(_('换入口可能短暂重连。刷新和测量不会切换入口。')),
          row(
            _('入口事务'),
            watch(() => txt('.imok-entry-result', controls)),
            run(_('读取应用结果'), () => actions()?.[0]),
            edit(_('查看恢复记录'), '.imok-readonly-panel')
          )
        ],
        edit(_('设置入口'), controls)
      ),
      card(
        _('入口候选'),
        [box, watch(() => txt('.rp-help[role=status]', controls))],
        run(_('同步候选'), () => actions()?.[1]),
        run(_('重新测量'), () => actions()?.[2])
      )
    ];
  }

  function routes() {
    const h = location.hash;
    if (h === '#imok-scope') {
      function choice(lan, title, description) {
        const item = act(
          div('vp-choice-body', el('b', '', title), el('small', '', description)),
          () => {
            open(_('编辑接管范围'), '.v3-scope', true);
            const control = q('[id="cbi-routepilot-main-scope"] select');
            if (control) {
              control.value = lan ? 'lan' : 'devices';
              control.dispatchEvent(new Event('change', { bubbles: true }));
            }
          },
          'choice'
        );
        const mark = el('span', '');
        item.append(mark);
        const sync = () => {
          const selected = scope() === lan;
          if (item.getAttribute('aria-pressed') === String(selected)) return;
          item.setAttribute('aria-pressed', String(selected));
          mark.textContent = selected ? '✓' : '›';
        };
        refresh.push(sync);
        sync();
        return item;
      }
      const selected = () =>
        scope()
          ? [].concat(field('lan_interfaces') || field('lan_interface') || []).filter(Boolean)
          : policy()
              .filter((p) => p.enabled === '1' && p.mode !== 'direct')
              .map((p) => p.name || p.mac);
      return [
        card(_('接管范围'), [
          div(
            'vp-choices',
            choice(false, _('按设备选择'), _('只接管指定设备，可逐台设置。')),
            choice(true, _('按局域网'), _('所选网段使用同一套策略。'))
          ),
          row(
            watch(() =>
              scope()
                ? _('所选局域网统一分流，单机策略暂不生效。')
                : _('不同设备可单独分流，共用家庭主线出口。')
            ),
            null,
            edit(_('编辑范围'), '.v3-scope', true)
          )
        ]),
        card(_('策略预览'), [
          metrics(
            [_('保存模式'), watch(() => (scope() ? _('按局域网') : _('按设备')))],
            [
              watch(() => (scope() ? _('已选接口') : _('匹配设备'))),
              watch(() => String(selected().length))
            ],
            [_('家庭主线出口'), watch(exit)]
          ),
          row(
            _('当前范围'),
            watch(() => selected().join('、') || _('未选择')),
            link(_('查看设备  ›'), 'cloudflare/devices')
          ),
          row(_('直连与 IPv6'), watch(ipv6Mode), edit(_('修改策略'), '.v3-options', true)),
          row(
            _('实际接管'),
            watch(() => txt('.rp-summary-connection > :first-child')),
            link(_('连接详情  ›'), 'overview#imok-check')
          )
        ])
      ];
    }
    if (h === '#imok-ipv6')
      return [
        card(_('IPv6 默认策略'), [
          row(
            _('当前出口'),
            watch(exit),
            edit(_('登记与核验'), '.v3-options', true, _('IPv6 登记与检查'), '.imok-ipv6-tools')
          ),
          row(_('处理方式'), watch(ipv6Mode), edit(_('修改策略'), '.v3-options', true)),
          note(
            watch(() =>
              field('ipv6_mode') === 'direct'
                ? _('直连流量会使用本地 IPv6，可能暴露宽带出口。')
                : _('只有通过核验的出口才能转发受管 IPv6 流量。')
            )
          )
        ])
      ];
    return [
      card(
        _('家庭共享出口'),
        [
          metrics(
            [_('已保存出口'), watch(exit)],
            [_('当前公网 IP'), watch(() => live()?.exit_ip)],
            [_('实际地区'), watch(() => txt('.rp-auth-badges > :last-child').replace(/^[✓○] /, ''))]
          ),
          row(
            _('家庭主线共用一个出口，独立客户端可单独选择。'),
            watch(() => txt('#imok-exit-check-help')),
            link(_('管理独立客户端  ›'), 'clients'),
            edit(_('更换出口'), '.v3-exit', true)
          )
        ],
        run(_('核验出口'), '.rp-center-summary .rp-summary-actions button')
      )
    ];
  }
  function devices() {
    const search = E('input', {
      type: 'search',
      placeholder: _('搜索名称、IP 或 MAC 地址'),
      'aria-label': _('搜索设备')
    });
    const list = div('vp-list');
    const mode = {
      bypass_cn: _('国内 IP 直连，其余代理'),
      global: _('全部代理'),
      gfw: _('仅代理名单内域名'),
      whitelist: _('仅直连名单内域名'),
      direct: _('保持原样，不接管')
    };
    const active = () => policy().filter((p) => p.enabled === '1' && p.mode !== 'direct');
    const guardCount = () => active().filter((p) => p.egress_guard === '1').length;
    const editGrid = () => open(_('管理设备策略'), '#rp-center-devices', true);
    function add() {
      const btn = q('.imok-device-grid .cbi-button-add');
      if (btn && !btn.disabled) btn.click();
      else editGrid();
    }
    let previous;
    function data() {
      return q('.v3-usage')?.imokUsage || [];
    }
    const total = () =>
      new Set([...policy(), ...data()].map((p) => (p.mac || '').toLowerCase())).size;
    function draw() {
      const rows = policy(),
        usage = data(),
        query = search.value.trim().toLowerCase();
      const key = JSON.stringify([rows, usage, query]);
      if (previous === key) return;
      previous = key;
      const measured = new Map(usage.map((p) => [p.mac.toLowerCase(), p]));
      const combined = rows.map((p) => {
        const k = (p.mac || '').toLowerCase(),
          item = measured.get(k);
        measured.delete(k);
        return { ...p, usage: item?.total };
      });
      for (const item of measured.values())
        combined.push({ name: item.name, mac: item.mac, usage: item.total });
      const results = combined.filter((p) =>
        [p.name, p.mac, p.ip].join(' ').toLowerCase().includes(query)
      );
      list.replaceChildren(
        results.length
          ? table(
              [_('设备'), _('分流模式'), _('断网保护'), _('累计用量'), _('操作')],
              results.map((p) => {
                const id = p['.name'];
                const editDevice = () => {
                  if (!id) return add();
                  const target = all('.imok-device-grid .cbi-section-table-row').find(
                    (r) => r.id === 'cbi-routepilot-' + id || r.dataset.sid === id
                  );
                  const btn = q('.cbi-button-edit', target);
                  if (btn && !btn.disabled) btn.click();
                  else editGrid();
                };
                return [
                  div('vp-copy', el('b', '', p.name || p.mac), el('small', '', p.ip || p.mac)),
                  p.enabled === '1'
                    ? mode[p.mode] || p.mode || '—'
                    : id
                      ? _('已停用')
                      : _('未设置'),
                  p.egress_guard === '1'
                    ? scope() || p.enabled !== '1' || p.mode === 'direct'
                      ? pill(_('已设置，当前暂停'))
                      : pill(_('已配置'), live()?.egress_guard === 'ready')
                    : '—',
                  act(pageShared.bytes(p.usage), () => open(_('全部流量'), '.v3-usage'), 'link'),
                  controls(
                    act(id ? _('编辑') : _('添加'), editDevice),
                    act(_('分流依据'), () => explain(p), 'link')
                  )
                ];
              })
            )
          : note(_('没有匹配的设备'))
      );
    }
    search.addEventListener('input', draw);
    draw();
    refresh.push(draw);
    return [
      card(
        _('家庭设备'),
        [
          metrics(
            [_('设备总数'), watch(() => String(total()))],
            [_('已选择接管'), watch(() => (scope() ? _('按局域网') : String(active().length)))],
            [
              _('已设断网保护'),
              watch(
                () =>
                  String(guardCount()) +
                  ' · ' +
                  _('当前范围适用') +
                  ' ' +
                  (scope() ? 0 : guardCount())
              )
            ]
          ),
          div(
            'vp-heading vp-search',
            search,
            link(_('查看接管范围  ›'), 'cloudflare/routing#imok-scope')
          ),
          list,
          row(
            _('设备策略'),
            watch(() => txt('#rp-center-devices .imok-panel-heading p')),
            act(_('管理策略'), editGrid, 'link'),
            run(_('刷新流量'), '.v3-usage button', 'link')
          )
        ],
        edit(_('全部流量'), '.v3-usage', false, _('设备流量'), null, 'link'),
        act(_('为什么这样分流'), () => explain(null), 'link'),
        run(_('保护检查'), '.v3-device-tools button', 'link'),
        act(_('＋ 添加设备'), add, 'primary')
      )
    ];
  }
  function dns() {
    const ops = '.imok-dns-operations';
    const config = '.imok-dns-settings > .imok-panel:first-child';
    const op = (i) => () => all('.imok-card-section button', q(ops))[i];
    return [
      card(
        _('DNS 解析'),
        [
          row(
            _('国内 DNS'),
            watch(() => field('dns_domestic') || _('自动')),
            edit(_('测试候选'), config, true, _('国内 DNS'), '.imok-card-section', 'link')
          ),
          row(
            _('代理 DNS'),
            watch(() => field('dns_foreign') || _('自动')),
            edit(_('测试候选'), config, true, _('代理 DNS'), '.imok-card-section', 'link')
          ),
          row(
            _('共用传输'),
            watch(() => String(field('dns_transport') || 'TCP').toUpperCase()),
            watch(() => txt('.rp-group-state'))
          ),
          row(
            _('独立缓存'),
            watch(() =>
              field('dns_cache') === '0'
                ? _('已关闭')
                : txt('.imok-dns-operations .imok-card-section p:nth-of-type(3)') || _('已启用')
            ),
            run(_('清理缓存'), op(0))
          ),
          row(
            _('最近检测'),
            watch(() => txt('.imok-dns-operations .imok-card-section:last-child p:nth-of-type(2)')),
            edit(_('解析明细'), ops, false, _('解析明细'), null, 'link'),
            run(_('检测解析'), op(1))
          )
        ],
        edit(_('修改 DNS'), config, true)
      ),
      card(_('IPv6 默认策略'), [
        row(
          watch(ipv6Mode),
          _('设备可单独覆盖'),
          link(_('修改策略'), 'cloudflare/routing#imok-ipv6', '')
        ),
        row(
          _('当前出口核验'),
          watch(exit),
          link(_('登记与核验  ›'), 'cloudflare/routing#imok-ipv6')
        )
      ]),
      card(
        _('WARP 启动解析'),
        row(_('启动解析方式'), watch(dnsMode), edit(_('启动解析设置'), '.v3-boot', true))
      )
    ];
  }
  function workers() {
    const step = (key, label, focus) =>
      act(label, () => {
        q('[aria-controls="imok-worker-' + key + '"]')?.click();
        open(label, '.imok-worker-workspace', false, focus);
      });
    const status = (k) => watch(() => txt('[aria-controls="imok-worker-' + k + '"] small'));
    return [
      card(
        _('Workers 备用线路'),
        [
          row(
            _('1　节点与授权'),
            status('deploy'),
            step('deploy', _('管理授权')),
            step('use', _('导入')),
            step('deploy', _('部署'))
          ),
          row(_('2　PROXYIP 主备顺序'), status('relay'), step('relay', _('候选池'))),
          row(_('3　优选入口'), status('scan'), step('scan', _('入口优选'))),
          row(_('4　独立检测'), status('use'), step('use', _('检测与启用'))),
          note(_('先独立检测，确认后再手动启用。切换线路可能短暂断网。'))
        ],
        watch(() => (live()?.backend === 'worker' ? _('已启用') : _('未确认启用')))
      ),
      card(_('备用节点'), [
        row(
          _('导入与部署记录'),
          watch(() => txt('.rp-auth-badges')),
          step('use', _('管理节点'))
        )
      ])
    ];
  }

  function runtime() {
    const versions = '.imok-runtime-grid > .imok-panel:first-child';
    const settings = '.imok-runtime-grid > .imok-panel:last-child';
    const facts = (key) => watch(() => txt('[data-runtime-fact="' + key + '"]'));
    const offline = '.imok-runtime-offline';
    const history = '.imok-runtime-history';
    const setup = q('.imok-runtime-setup');
    const install = q('.imok-runtime-setup > .rp-summary-actions button');
    const recover = q('.imok-runtime-recovery');
    return [
      card(
        _('WARP 运行组件'),
        [
          metrics(
            [_('本机版本'), facts('local')],
            [_('可用版本'), facts('latest')],
            [_('检查频率'), watch(() => txt('.imok-runtime-field select option:checked'))]
          ),
          q('.rp-page-content > .imok-runtime-notice[role=alert]') &&
            note(txt('.rp-page-content > .imok-runtime-notice[role=alert]')),
          recover &&
            row(
              _('上次维护需要核对'),
              txt('[role=alert]', recover),
              edit(_('核对未完成维护'), '.imok-runtime-recovery')
            ),
          setup &&
            install &&
            row(
              _('首次安装'),
              txt('.imok-runtime-notice', setup),
              edit(_('安装详情'), '.imok-runtime-setup'),
              run(install.textContent, install, 'primary')
            ),
          row(
            _('自动检查'),
            watch(
              () =>
                txt('.imok-runtime-grid .rp-status-badge') || _('仅提示新版本，升级需要手动确认。')
            ),
            edit(_('调整频率'), settings)
          ),
          row(_('安装与升级'), _('升级前创建运行组件恢复副本。'), edit(_('下载与升级'), settings)),
          row(
            _('首次安装与离线包'),
            _('离线导入运行环境，核对文件校验码。'),
            edit(_('离线安装'), offline)
          ),
          row(_('版本信息'), facts('checked'), edit(_('版本检查详情'), versions))
        ],
        run(_('检查更新'), versions + ' button')
      ),
      card(_('恢复副本与回滚'), [
        row(
          _('恢复副本'),
          watch(
            () =>
              txt('.imok-runtime-history-controls select option:checked') || _('等待确认可用副本')
          ),
          edit(_('管理与回滚'), history)
        ),
        row(_('软件来源与适用范围'), null, edit(_('查看说明'), '.imok-runtime-about'))
      ]),
      !setup && !recover && link(_('继续设置'), 'cloudflare/account')
    ];
  }
  function clients() {
    const actions = '.imok-client-header .rp-backup-actions';
    const list = div('vp-list');
    let signature;
    function draw() {
      const items = all('.imok-client-list .imok-client-item');
      const key =
        items.map((b) => b.textContent + b.dataset.network + b.dataset.delivery).join('|') +
        txt('.imok-client-empty');
      if (signature === key) return;
      signature = key;
      list.replaceChildren(
        items.length
          ? table(
              [_('客户端'), _('注册状态'), _('独立出口'), _('配置交付'), _('操作')],
              items.map((item, i) => {
                const openItem = () => all('.imok-client-list .imok-client-item')[i]?.click();
                return [
                  div(
                    'vp-copy',
                    act(txt('strong', item), openItem, 'link'),
                    el('small', '', txt('span', item).split(' · ')[0])
                  ),
                  txt('small', item),
                  item.dataset.network || '—',
                  item.dataset.delivery || '—',
                  act(_('管理'), openItem)
                ];
              })
            )
          : note(txt('.imok-client-empty') || txt('.imok-client-list') || _('等待读取客户端'))
      );
    }
    draw();
    refresh.push(draw);
    return [
      card(
        _('我的客户端'),
        [
          list,
          note(_('每个客户端可单独选择协议和出口。注册和导出完成后，仍需在手机上核验实际连接。'))
        ],
        run(_('刷新列表'), actions + ' button:first-child', 'link'),
        run(_('新增客户端'), actions + ' button:last-child', 'primary')
      )
    ];
  }
  function clientDetail() {
    const panel = q('.imok-client-detail');
    const identity = q(':scope > .imok-panel:first-child', panel);
    const network = q('.imok-client-methods > .imok-panel:first-child', panel);
    const delivery = q('.imok-client-methods > .imok-panel:nth-child(2)', panel);
    const params = q(':scope > .imok-panel:not(:first-child)', panel);
    const advanced = q(':scope > [data-detail="danger"]', panel);
    const item = q('.imok-client-item[aria-pressed=true]');
    if (!identity || !item) return [];
    const facts = all('.imok-client-facts dd', identity);
    const extra = all(':scope > *', panel).filter(
      (n) => n !== identity && !n.matches('.imok-client-methods') && n !== params && n !== advanced
    );
    const body = [
      metrics(
        [_('客户端协议'), txt('span', item).split(' · ')[0]],
        [_('团队'), facts[0]?.textContent],
        [_('独立出口'), item.dataset.network]
      ),
      row(
        _('1　授权与注册'),
        txt('.imok-client-state', identity),
        edit(_('注册信息'), identity),
        ...all('.rp-backup-actions button', identity).map((b) => run(b.textContent, b))
      ),
      ...extra.map((n) => row(txt('h3,summary', n) || _('注册与授权'), null, edit(_('查看'), n)))
    ];
    if (network)
      body.push(row(_('2　独立出口'), item.dataset.network, edit(_('更换出口'), network)));
    if (delivery)
      body.push(
        row(
          _('3　导入设备'),
          item.dataset.delivery,
          edit(_('配置与导入'), delivery),
          ...all('.rp-backup-actions button', delivery)
            .filter((b) => !b.hidden)
            .map((b) => run(b.textContent, b))
        )
      );
    if (params)
      body.push(
        row(_('连接参数'), _('入口、端口、DNS 与高级连接参数'), edit(_('修改参数'), params))
      );
    // Use the native action and name check directly. Drafts also have an
    // advanced panel for future delivery, unrelated to identity management.
    if (advanced) {
      const action = q('.rp-backup-actions button', advanced);
      body.push(
        row(
          _('撤销与删除'),
          txt('.rp-help', advanced),
          action ? run(action.textContent, action, 'vp-danger') : null
        )
      );
      const error = txt('.imok-client-error', identity) || txt('.imok-client-error', delivery);
      if (error) body.push(E('p', { class: 'imok-client-error', role: 'alert' }, [error]));
    }
    return [
      run(_('‹　返回客户端列表'), '.v3-client-back', 'link'),
      card(txt('strong', item), body, pill(txt('small', item), !!delivery))
    ];
  }
  function protection() {
    return [
      card(_('运行保护'), [
        row(
          _('内存紧张时恢复 WARP'),
          _('按匿名内存、整机可用内存和持续时间综合判断。'),
          watch(memory),
          edit(_('调整'), '.v3-protection', true)
        ),
        row(
          _('每日定时重建 WARP'),
          _('运行满 6 小时后，当地时间 04:00 至 05:00 最多执行一次。'),
          watch(() => (field('warp_daily_rebuild') === '0' ? _('已关闭') : _('已开启'))),
          edit(_('调整'), '.v3-protection', true)
        ),
        note(_('重建会短暂断开连接，时区未确认时暂缓定时任务。')),
        edit(_('查看触发条件'), '.v3-protection', true, _('运行保护'), null, 'link')
      ]),
      card(
        _('保护与恢复事件'),
        row(
          _('最近事件'),
          _('查看连接恢复、内存观测与保护状态变化。'),
          link(_('保护记录  ›'), 'overview#imok-guard-history'),
          link(_('事件记录  ›'), 'overview#imok-runtime-diagnostics')
        )
      )
    ];
  }
  function diagnosis() {
    const fact = (k) => watch(() => txt('[data-fact="' + k + '"] dd'));
    const i = root.dataset.item;
    if (i === '0')
      return [
        card(
          _('连接检查'),
          [
            row(
              watch(() => txt('.rp-overview-state')),
              watch(() => txt('.v3-state p')),
              link(_('检查网站'), 'overview#imok-network-diagnostics', '')
            ),
            note(_('结果来自路由器，终端是否可用仍需在设备上核验。'))
          ],
          run(_('重新检查'), '.v3-probe')
        ),
        card(
          _('逐项结果'),
          [
            row(_('入口握手'), fact('protocol'), fact('tunnel')),
            row(
              _('出口验证'),
              fact('exit'),
              watch(() => live()?.exit_ip)
            ),
            row(_('接管范围'), fact('scope'), fact('applied')),
            row(_('断网保护'), fact('guard'), link(_('保护记录'), 'overview#imok-guard-history')),
            row(
              _('DNS 解析'),
              _('按生效的上游设置检测'),
              link(_('检测 DNS'), 'cloudflare/dns#imok-dns-test')
            ),
            row(
              _('网站连通'),
              fact('website'),
              link(_('查看详情'), 'overview#imok-network-diagnostics')
            ),
            row(_('终端联网'), fact('terminal'), run(_('连接详情'), '.v3-foot .v3-text'))
          ],
          link(_('事件记录'), 'overview#imok-runtime-diagnostics')
        )
      ];
    if (i === '1')
      return [
        card(
          _('网站与 DNS 检测'),
          [
            row(_('网站连通性'), fact('website'), run(_('一键检测全部'), '.imok-web-tests button')),
            row(
              _('分组检查'),
              _('分别显示直连和代理网站结果'),
              edit(_('检查明细'), '.imok-web-tests')
            )
          ],
          link(_('检测 DNS'), 'cloudflare/dns#imok-dns-test', '')
        ),
        card(_('解析设置'), [
          row(
            _('设备 DNS'),
            watch(
              () =>
                [field('dns_domestic'), field('dns_foreign')].filter(Boolean).join(' / ') ||
                _('自动')
            ),
            link(_('调整 DNS'), 'cloudflare/dns', '')
          ),
          row(
            _('WARP 启动 DNS'),
            watch(dnsMode),
            link(_('修改设置'), 'cloudflare/dns#imok-bootstrap', '')
          ),
          row(
            _('接收观测'),
            _('UDP 队列、丢包与内部名称'),
            edit(_('查看详情'), '#imok-network-diagnostics > details')
          )
        ])
      ];
    if (i === '2')
      return [
        card(_('对比测速'), [
          div(
            'vp-choices',
            link(_('家庭出口'), 'cloudflare/routing#imok-compare', 'choice'),
            link(_('连接协议'), 'cloudflare/account#imok-comparison', 'choice')
          ),
          note(_('切换测速会临时暂停受管代理流量，受保护设备保持断网。')),
          row(
            _('当前主线'),
            watch(() => exit() + ' · ' + (live()?.protocol || _('待核验'))),
            edit(_('线路测速'), '.v3-speed-panel')
          )
        ]),
        card(_('最近结果'), [
          row(
            _('家庭出口'),
            _('各出口的连接耗时和下载记录'),
            link(_('查看结果'), 'cloudflare/routing#imok-compare')
          ),
          row(
            _('连接协议'),
            'MASQUE / WireGuard',
            link(_('查看结果'), 'cloudflare/account#imok-comparison')
          )
        ])
      ];
    const log = div('vp-list');
    let prev;
    const draw = () => {
      const items = all('#imok-runtime-diagnostics > div > p').map((n) => n.textContent);
      const key = JSON.stringify(items);
      if (key === prev) return;
      prev = key;
      log.replaceChildren(
        ...(items.length
          ? items.map((s) => {
              const [time, ...t] = s.split(' · ');
              return row(t.length ? t.join(' · ') : time, t.length ? time : '');
            })
          : [note(_('暂无事件记录'))])
      );
    };
    draw();
    refresh.push(draw);
    return [
      card(
        _('事件记录'),
        log,
        edit(_('保护记录'), '#imok-guard-history'),
        act(_('刷新记录'), () => location.reload())
      ),
      edit(
        _('连接记录与开关说明'),
        '#imok-runtime-diagnostics',
        false,
        _('连接记录与开关说明'),
        null,
        'link'
      )
    ];
  }

  function backup() {
    const exp = '.imok-backup-layout > .imok-panel:first-child';
    const imp = '.imok-backup-layout > .imok-panel:last-child';
    return [
      card(
        _('配置备份'),
        [
          row(_('已包含'), txt('.imok-panel-body .rp-help', q(exp))),
          row(
            _('需另行核对'),
            _('登录身份、订阅、备用授权、运行环境、个人规则和历史统计需另行核对。')
          )
        ],
        run(_('导出个人规则'), exp + ' .imok-personal-export'),
        run(_('导出配置'), exp + ' button', 'primary')
      ),
      card(_('导入与迁移'), [
        note(_('确认导入后，主开关与单机策略保持关闭。策略内容继续保留。')),
        row(
          _('导入预览'),
          _('v2 / v3 设置或个人规则 · 256 KiB · 配置最多 64 节'),
          edit(_('选择文件'), imp)
        )
      ])
    ];
  }
  function rules() {
    const families = [
      ['china', _('中国 IP')],
      ['china_domains', _('中国域名')],
      ['gfw', _('代理域名')],
      ['whitelist', _('直连域名')]
    ];
    const panelFor = (k) => q('[id="cbi-routepilot-main-' + k + '"]')?.closest('.imok-panel');
    if (page === 'rules-sources')
      return [
        card(
          _('更新计划'),
          row(
            _('自动更新频率'),
            watch(() =>
              field('update_hours') === '0'
                ? _('关闭')
                : String(field('update_hours') || '—') + ' ' + _('小时')
            ),
            edit(_('调整频率'), panelFor('update_hours'), true)
          ),
          run(_('刷新规则状态'), '.rp-page-content > .cbi-section button')
        ),
        card(
          _('订阅来源'),
          families.map(([k, name]) =>
            row(
              name,
              watch(() => {
                const address = field(k + '_url');
                if (!address) return _('未设置');
                try {
                  return new URL(address).hostname;
                } catch {
                  return _('请核对地址');
                }
              }),
              edit(_('编辑来源'), panelFor(k + '_url'), true, name)
            )
          )
        )
      ];
    if (page === 'rules-custom')
      return [
        card(_('自定义分流'), [
          ...[
            ['custom_direct_domains', _('始终直连域名')],
            ['custom_proxy_domains', _('始终代理域名')],
            ['custom_direct_ips', _('始终直连 IPv4 / CIDR')],
            ['custom_proxy_ips', _('始终代理 IPv4 / CIDR')]
          ].map(([key, title]) => {
            const selector = '[id="cbi-routepilot-main-' + key + '"]';
            const desc = watch(() => {
              const entries = []
                .concat(field(key) || [])
                .flatMap((s) => String(s).split(/[\s,]+/))
                .filter(Boolean);
              return entries.length + ' ' + _('条') + ' · ' + (entries[0] || _('暂无条目'));
            });
            return row(title, desc, edit(_('编辑清单'), panelFor(key), true, title, selector));
          }),
          note(_('个人清单独立保存，订阅更新不会清空。'))
        ])
      ];
    const sections = all('.rp-page-content > .cbi-section'),
      info = sections.at(-1);
    const panel = (i) => all('.imok-settings-pair .imok-panel', info)[i];
    const action = (i) => () => all(':scope > .rp-summary-actions button', info)[i];
    const candidate = '#imok-rules-candidate';
    const warning = div(
      'vp-banner vp-candidate',
      div(
        'vp-copy',
        el(
          'b',
          '',
          watch(() => txt(candidate + ' [role=alert]'))
        ),
        el(
          'small',
          '',
          watch(() => txt(candidate + ' p:nth-child(2)'))
        )
      ),
      run(_('核对并应用异常候选'), candidate + ' button')
    );
    const showWarning = () => {
      warning.hidden = !q(candidate + ' [role=alert]');
    };
    showWarning();
    warning.setAttribute('role', 'alert');
    refresh.push(showWarning);
    return [
      warning,
      card(
        _('版本与订阅'),
        [
          row(
            _('下载版本'),
            watch(() => txt('.imok-panel-body p', panel(1))),
            edit(_('版本详情'), panel(1))
          ),
          row(
            _('更新计划'),
            watch(() => txt('.imok-panel-body p', panel(0))),
            edit(_('计划详情'), panel(0)),
            link(_('编辑来源'), 'rules/sources', '')
          ),
          row(
            _('来源与校验'),
            watch(() => txt('.imok-panel-body p:nth-child(2)', panel(1))),
            edit(_('校验摘要'), '.imok-rule-source-summary')
          ),
          row(
            _('本次订阅更新变化'),
            watch(() => txt('.rp-rule-summary:not(.imok-rule-source-summary) p')),
            edit(_('查看全部'), info)
          ),
          note(_('订阅更新和回退均保留个人调整。')),
          controls(run(_('恢复上一版'), action(1)), run(_('立即更新'), action(2), 'primary'))
        ],
        run(_('刷新规则状态'), action(0), 'link')
      ),
      card(
        _('规则更新反馈'),
        row(
          _('最近更新'),
          watch(() => txt('p', sections[0])),
          edit(_('查看详情'), sections[0])
        )
      )
    ];
  }
  function init() {
    const details = q('.v3-boot > details');
    if (details) details.open = true;
    if (page === 'rules-manage') {
      const section = q('.rp-page-content > .cbi-section');
      if (section && !q('.vp-heading', section)) {
        const add = q('.imok-rule-tools > .imok-panel');
        const summary = q(':scope > .imok-panel', section);
        section.prepend(
          bar(
            _('规则库'),
            edit(_('规则版本'), summary),
            edit(_('个人新增'), add, false, _('个人新增'), null, 'primary')
          )
        );
        section.classList.add('vp-card');
        add?.classList.add('vp-aux');
        summary?.classList.add('vp-aux');
      }
    }
    if (page === 'routing') {
      const dir = q('.v3-compare');
      if (dir) {
        dir.open = true;
        const title = q('summary span', dir);
        if (title) title.textContent = _('账户网络');
      }
    }
  }
  function rebuild(redraw = false) {
    close();
    refresh = [];
    const h = location.hash;
    let cards = [];
    if (page === 'account') cards = h === '#imok-protection' ? protection() : mainLine();
    if (page === 'routing') cards = routes();
    if (page === 'endpoint') cards = entry();
    if (page === 'devices') cards = devices();
    if (page === 'dns') cards = dns();
    if (page === 'workers') cards = workers();
    if (page === 'runtime' && q('.imok-runtime-grid')) cards = runtime();
    if (page === 'backup') cards = backup();
    if (['rules-overview', 'rules-custom', 'rules-sources'].includes(page)) cards = rules();
    if (page === 'clients')
      cards = root.hasAttribute('data-client-open') ? clientDetail() : clients();
    if (page === 'overview' && root.dataset.section === 'diag') cards = diagnosis();
    const separate = page === 'routing' && !['#imok-scope', '#imok-ipv6'].includes(h);
    root.classList.toggle('vp-network', separate);
    root.classList.toggle('vp-designed', !!cards.length);
    if (cards.length && q('.rp-center-summary')) {
      const links = [edit(_('运行状态'), '.rp-center-summary', false, _('运行状态'), null, 'link')];
      if (q('.imok-first-setup'))
        links.push(edit(_('设置向导'), '.imok-first-setup', false, _('首次设置'), null, 'link'));
      if (page === 'workers')
        links.push(edit(_('全部设置'), '#rp-center-workers', false, _('备用线路'), null, 'link'));
      if (page === 'devices')
        links.push(edit(_('设备策略'), '.imok-device-panel', true, _('设备策略'), null, 'link'));
      cards.push(div('vp-secondary', ...links));
    }
    desk.replaceChildren(...cards.filter(Boolean));
    init();
    const targets = {
      '#imok-protocol': ['.v3-protocol', _('主线路协议'), true],
      '#imok-comparison': ['.cbi-map > .imok-panel:not(.imok-first-setup)', _('协议对比测速')],
      '#imok-bootstrap': ['.v3-boot', _('启动解析设置'), true],
      '#imok-dns-test': ['.imok-dns-operations', _('DNS 检测')],
      '#imok-usage': ['.v3-usage', _('设备流量')],
      '#imok-guard-history': ['#imok-guard-history', _('断网保护记录')],
      '#imok-rollback': ['.imok-runtime-history', _('恢复副本与回滚')]
    };
    if (/^#imok-worker-(deploy|relay|scan|use)$/.test(h))
      targets[h] = ['.imok-worker-workspace', _('备用线路')];
    const dest = targets[h];
    if (!redraw && dest && q(dest[0]))
      requestAnimationFrame(() => {
        if (root.isConnected && location.hash === h && !editor) open(dest[1], dest[0], dest[2]);
      });
  }
  function update() {
    if (!root.isConnected) return;
    if (editor && !editor.isConnected) close();
    view.checkBackendVersion?.();
    for (const draw of refresh) draw();
  }
  if (['overview', 'account', 'endpoint'].includes(page)) {
    const banner = div('vp-banner vp-candidate vp-version');
    banner.setAttribute('role', 'status');
    banner.hidden = true;
    desk.before(banner);
    const footer = q('.v3-footer > span');
    const valid = (v) => typeof v === 'string' && /^\d+\.\d+\.\d+-\d+$/.test(v);
    const checkVersion = () => {
      const installed = state().packageVersion;
      const status = current();
      const reported = status?.supervisor_version;
      const active = valid(reported) ? reported : null;
      const tag = valid(installed) ? 'imOK ' + installed : 'imOK';
      const label = tag + (active ? ' · ' + _('后台') + ' ' + active : '');
      if (footer && footer.textContent !== label) footer.textContent = label;
      let message = '';
      if (status && valid(installed) && installed !== active) {
        message =
          tag +
          ' · ' +
          (active ? _('当前后台版本') + ' ' + active : _('后台未报告版本')) +
          '。' +
          (active
            ? _('请在方便时重启 imOK 插件以加载新版后台。')
            : _('若刚升级且尚未重启，请在方便时重启 imOK 插件。')) +
          _('重启可能短暂中断代理连接，无需重启路由器。');
      }
      if (banner.textContent !== message) banner.textContent = message;
      banner.hidden = !message;
    };
    view.checkBackendVersion = checkVersion;
    checkVersion();
  }
  if (page === 'clients')
    for (const message of all('.imok-client-notice')) root.insertBefore(message, desk);
  const pending = div(
    'vp-banner',
    el('span', '', _('本页有未提交的编辑，请核对后保存。')),
    act(
      _('核对并应用'),
      () => root.parentElement.querySelector('.cbi-page-actions .cbi-button-apply')?.click(),
      'link'
    )
  );
  pending.hidden = true;
  desk.before(pending);
  view.markDraft = (dirty) => {
    pending.hidden = !dirty;
  };
  view.revealInvalid = (invalid) => {
    const block = invalid.closest('.v3-fold,.v3-exit,.imok-panel');
    if (block) open(_('请修正配置'), block, true);
  };
  view.refreshPanels = update;
  rebuild();
  const renderHash = () => {
    if (!root.isConnected) {
      window.removeEventListener('hashchange', renderHash);
      return;
    }
    rebuild();
  };
  window.addEventListener('hashchange', renderHash);
  const map = q('.cbi-map');
  if (map)
    new MutationObserver(() => {
      if (root.isConnected) rebuild();
    }).observe(map, { childList: true });
  if (page === 'clients') {
    const observer = new MutationObserver(() => {
      if (root.isConnected) rebuild();
    });
    observer.observe(root, { attributes: true, attributeFilter: ['data-client-open'] });
    observer.observe(q('.imok-client-detail'), { childList: true });
    observer.observe(q('.imok-client-list'), { childList: true });
  }
  if (page === 'runtime') {
    // A poll replaces the underlying panels. Reopen only the same logical panel,
    // never a dismissed deep link or a setup step that has finished.
    root.beforeRuntimeDraw = (reason) => {
      const old = editor;
      const saved = sheet;
      const scroll = old?.scrollTop;
      const controls = 'input,select,textarea,button,a[href],summary';
      const active = document.activeElement;
      const index = old ? all(controls, old).indexOf(active) : -1;
      const range =
        index >= 0 && active.selectionStart != null
          ? [active.selectionStart, active.selectionEnd, active.selectionDirection]
          : null;
      const expanded = old ? all('details', old).map((item) => item.open) : [];
      const trigger = saved?.previous?.textContent;
      return () => {
        if (!root.isConnected) return;
        rebuild(true);
        if (
          !saved?.selector ||
          !q(saved.selector) ||
          document.querySelector('.modal-overlay-active,dialog[open]')
        )
          return;
        const previous = all('button', desk).find((b) => b.textContent === trigger);
        open(saved.title, saved.selector, false, null, previous);
        all('details', editor).forEach((item, i) => {
          if (expanded[i] != null) item.open = expanded[i];
        });
        const upload = reason === 'uploaded' && saved.selector === '.imok-runtime-offline';
        const target = upload ? q('input[type=text]', editor) : all(controls, editor)[index];
        if (
          target &&
          !target.disabled &&
          (upload ||
            (target.tagName === active.tagName &&
              target.type === active.type &&
              (target.tagName !== 'BUTTON' || target.textContent === active.textContent)))
        ) {
          target.focus({ preventScroll: true });
          if (!upload && range && target.setSelectionRange) target.setSelectionRange(...range);
        }
        editor.scrollTop = scroll;
        if (upload && target) target.scrollIntoView({ block: 'nearest' });
      };
    };
  }
  if (page === 'rules-overview')
    new MutationObserver(update).observe(main, {
      subtree: true,
      characterData: true,
      childList: true,
      attributes: true,
      attributeFilter: ['disabled']
    });
  const observed = q('.rp-center-summary') || q('.imok-runtime-grid');
  if (observed)
    new MutationObserver(update).observe(observed, {
      childList: true,
      characterData: true,
      subtree: true
    });
  for (const selector of [
    '.rp-endpoint-card',
    '.imok-readonly-panel',
    '.v3-usage',
    '.imok-worker-nav',
    '.imok-dns-operations',
    '.imok-runtime-notice'
  ]) {
    const area = q(selector);
    if (area)
      new MutationObserver(update).observe(area, {
        subtree: true,
        characterData: true,
        childList: true,
        attributes: true,
        attributeFilter: ['disabled']
      });
  }
}
return baseclass.extend({ mount });
