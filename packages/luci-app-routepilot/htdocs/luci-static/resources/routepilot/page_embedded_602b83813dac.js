'use strict';
'require baseclass';

// Each route still owns one LuCI view, form and set of polls. Hashes select
// presentations of the same live view without reloading or copying settings.

function navigation() {
  return [
    ['home', _('概览'), _('概览'), [['overview', '']]],
    [
      'devices',
      _('设备与分流'),
      _('设备'),
      [
        ['cloudflare/devices', _('设备策略')],
        ['cloudflare/routing#imok-scope', _('接管范围')],
        ['rules/manage', _('网站规则')],
        ['cloudflare/dns', _('DNS 与 IPv6')]
      ]
    ],
    [
      'line',
      _('家庭线路'),
      _('线路'),
      [
        ['cloudflare/account', _('主线路')],
        ['cloudflare/endpoint', _('连接入口')],
        ['cloudflare/routing', _('共享出口')],
        ['cloudflare/workers', _('备用线路')]
      ]
    ],
    ['clients', _('独立客户端'), _('客户端'), [['clients', '']]],
    [
      'diag',
      _('网络诊断'),
      _('诊断'),
      [
        ['overview#imok-check', _('连接检查')],
        ['overview#imok-network-diagnostics', _('网站与 DNS')],
        ['overview#imok-speed', _('对比测速')],
        ['overview#imok-runtime-diagnostics', _('事件记录')]
      ]
    ],
    [
      'system',
      _('系统维护'),
      _('维护'),
      [
        ['runtime', _('安装与更新')],
        ['backup', _('备份迁移')],
        ['cloudflare/account#imok-protection', _('运行保护')]
      ]
    ]
  ];
}
function selected(page, hash) {
  if (page === 'overview') {
    if (hash === '#imok-guard-history') return [4, 3];
    const n = [
      '#imok-check',
      '#imok-network-diagnostics',
      '#imok-speed',
      '#imok-runtime-diagnostics'
    ].indexOf(hash);
    return n >= 0 ? [4, n] : [0, 0];
  }
  if (page === 'account' && hash === '#imok-protection') return [5, 2];
  if (page === 'routing' && hash === '#imok-scope') return [1, 1];
  if (page === 'routing' && hash === '#imok-ipv6') return [1, 3];
  if (page.startsWith('rules-')) return [1, 2];
  return (
    {
      account: [2, 0],
      endpoint: [2, 1],
      routing: [2, 2],
      workers: [2, 3],
      devices: [1, 0],
      dns: [1, 3],
      clients: [3, 0],
      runtime: [5, 0],
      backup: [5, 1]
    }[page] || [0, 0]
  );
}
function link(base, url, label, cl, active) {
  return E(
    'a',
    { class: cl, href: base + '/' + url, 'aria-current': active ? 'page' : null },
    label
  );
}
function button(label, fn, cl) {
  return E('button', { type: 'button', class: cl || 'v3-text', click: fn }, label);
}
function svg(tag, attributes) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const key of Object.keys(attributes)) el.setAttribute(key, attributes[key]);
  return el;
}
function icon(key) {
  const paths = {
    moon: 'M21 14a9.5 9.5 0 1 1-11-11 8.5 8.5 0 0 0 11 11Z',
    help: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M9 9c0-4 7-4 6 0 0 2-3 2-3 5m0 3v.2',
    devices: 'M12 17H3V5h16v4M6 21h6m-3-4v4M15 11h7v10h-7zM18 18h1',
    router: 'M4 16V5m16 11V5M2 14h20v6H2zM6 17h.5M10 17h.5M15 17h3',
    cloud: 'M5 18a4 4 0 0 1 0-8 7 7 0 0 1 13-1 4.5 4.5 0 0 1 0 9zM12 11v4m-2-2 2 2 2-2',
    globe: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M3 12h18M12 3c-5 4-5 14 0 18 5-4 5-14 0-18',
    shield: 'M12 2 4 5v7q0 6 8 10 8-4 8-10V5zM9 12l2 2 4-5',
    pulse: 'M2 12h5l3-8 4 16 3-8h5'
  };
  const el = svg('svg', {
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    'stroke-width': 1.7,
    'stroke-linecap': 'round',
    'stroke-linejoin': 'round',
    'aria-hidden': 'true'
  });
  el.appendChild(svg('path', { d: paths[key] }));
  return el;
}
function brand() {
  const el = svg('svg', { viewBox: '0 0 40 40', 'aria-hidden': 'true' });
  el.append(
    svg('rect', { width: 40, height: 40, rx: 12, fill: '#205fe6' }),
    svg('path', {
      d: 'M10 21v7M17 13v15m13-15-11 9 11 6',
      stroke: '#fff',
      'stroke-width': 3.7,
      fill: 'none',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round'
    }),
    svg('circle', { cx: 10, cy: 14, r: 2.5, fill: '#86e6e2' })
  );
  return el;
}
function modal(ui, title, nodes) {
  const close = button(_('关闭'), () => ui.hideModal(), 'btn');
  return ui.showModal(
    title,
    [...nodes, E('div', { class: 'right' }, close)],
    'imok-dialog',
    'v3-modal'
  );
}
function guide(base, ui) {
  const items = [
    [_('实际生效状态'), 'overview#imok-check'],
    [_('流量与采样'), 'overview#imok-traffic'],
    [_('线路诊断明细'), 'overview#imok-network-diagnostics'],
    [_('设备断网保护记录'), 'overview#imok-guard-history'],
    [_('离线安装与自检'), 'runtime'],
    [_('恢复副本与回滚'), 'runtime#imok-rollback'],
    [_('登录准备和授权'), 'cloudflare/account'],
    [_('主线路协议'), 'cloudflare/account#imok-protocol'],
    [_('每日重建 WARP'), 'cloudflare/account#imok-protection'],
    [_('内存恢复条件'), 'cloudflare/account#imok-protection'],
    [_('入口同步与地址来源'), 'cloudflare/endpoint'],
    [_('入口测量与优选'), 'cloudflare/endpoint'],
    [_('故障切换与人工恢复'), 'cloudflare/endpoint'],
    [_('局域网接口多选'), 'cloudflare/routing#imok-scope'],
    [_('单出口检测与测速'), 'cloudflare/routing#imok-compare'],
    [_('IPv6 登记与检查'), 'cloudflare/routing#imok-ipv6'],
    [_('设备策略开关与模式'), 'cloudflare/devices'],
    [_('设备断网保护'), 'cloudflare/devices'],
    [_('在线设备与流量'), 'cloudflare/devices#imok-usage'],
    [_('DNS 传输与缓存'), 'cloudflare/dns'],
    [_('WARP 启动解析'), 'cloudflare/dns#imok-bootstrap'],
    [_('解析明细与草稿'), 'cloudflare/dns'],
    [_('Workers 部署与授权'), 'cloudflare/workers#imok-worker-deploy'],
    [_('PROXYIP 主备候选池'), 'cloudflare/workers#imok-worker-relay'],
    [_('备用入口优选'), 'cloudflare/workers#imok-worker-scan'],
    [_('节点导入与部署记录'), 'cloudflare/workers#imok-worker-use'],
    [_('异常候选审核'), 'rules/overview'],
    [_('规则版本与运行计划'), 'rules/overview'],
    [_('订阅来源与更新间隔'), 'rules/sources'],
    [_('规则分类与检索'), 'rules/manage'],
    [_('四类自定义清单'), 'rules/custom'],
    [_('邮箱与服务授权'), 'clients'],
    [_('客户端参数与临时试用'), 'clients'],
    [_('私密订阅与导出'), 'clients'],
    [_('迁移后策略确认'), 'backup'],
    [_('导出与导入校验'), 'backup']
  ];
  const empty = E('p', { hidden: true }, _('未找到匹配功能'));
  const rows = items.map(([name, url], i) => {
    const a = link(base, url, [E('small', {}, String(i + 1).padStart(2, '0')), name], 'v3-entry');
    a.addEventListener('click', () => {
      ui.hideModal();
      if (a.href === window.location.href)
        focusSection(document.querySelector('.imok-v3'), window.location.hash);
    });
    return a;
  });
  const input = E('input', {
    type: 'search',
    'aria-label': _('查找功能'),
    placeholder: _('查找功能，例如 DNS、入口、备份'),
    input: () => {
      let count = 0;
      for (const row of rows) {
        row.hidden = !row.textContent.toLowerCase().includes(input.value.trim().toLowerCase());
        if (!row.hidden) count++;
      }
      empty.hidden = !!count;
    }
  });
  modal(ui, _('功能索引'), [input, E('div', { class: 'v3-catalog' }, rows), empty]);
  input.focus();
}
function focusSection(root, hash) {
  if (!root) return;
  if (/^#imok-worker-(deploy|relay|scan|use)$/.test(hash)) {
    const a = root.querySelector('[aria-controls="' + hash.slice(1) + '"]');
    if (a) a.click();
  }
  const target = {
    '#imok-worker-deploy': '.imok-worker-workspace',
    '#imok-worker-relay': '.imok-worker-workspace',
    '#imok-worker-scan': '.imok-worker-workspace',
    '#imok-worker-use': '.imok-worker-workspace',
    '#imok-bootstrap': '.v3-boot',
    '#imok-usage': '.imok-device-usage-scroll, #rp-center-devices + .imok-panel',
    '#imok-compare': '.imok-directory-panel',
    '#imok-ipv6': '.imok-ipv6-tools',
    '#imok-comparison': '.cbi-map > .imok-panel:not(.imok-first-setup)',
    '#imok-protocol': '[id="cbi-routepilot-main-warp_protocol"]',
    '#imok-traffic': '.rp-traffic-section',
    '#imok-guard-history': '#imok-guard-history',
    '#imok-rollback': '.imok-runtime-history',
    '#imok-protection': '.v3-protection'
  }[hash];
  const el = target && root.querySelector(target);
  if (el) {
    if (el.tagName === 'DETAILS') el.open = true;
    el.scrollIntoView({ block: 'start' });
  }
}

function graph(bytes) {
  let history = null,
    range = 7,
    signature;
  const plot = E('div', { class: 'v3-plot' });
  const caption = E('small');
  const buttons = [
    [_('近期速率'), 0],
    [_('7 天'), 7],
    [_('30 天'), 30]
  ].map(([label, value]) => {
    return button(
      label,
      () => {
        range = value;
        paint(history);
      },
      'v3-choice'
    );
  });
  function paint(data) {
    history = data;
    const end = Date.parse((data?.today || '') + 'T12:00:00Z');
    const series = [];
    function point(label, v, partial) {
      const counts = ['proxy_up', 'proxy_down', 'direct_up', 'direct_down'].map((k) => v?.[k]);
      const valid = counts.every((n) => Number.isFinite(n) && n >= 0);
      series.push({
        label,
        partial,
        values: valid ? [counts[0] + counts[1], counts[2] + counts[3]] : null
      });
    }
    if (range && Number.isFinite(end)) {
      for (let i = range - 1; i >= 0; i--) {
        const key = new Date(end - i * 86400000).toISOString().slice(0, 10),
          day = data.days?.[key];
        point(key.slice(5), day?.bytes, day?.partial);
      }
    } else if (!range && Array.isArray(data?.history)) {
      let last;
      for (const item of data.history.slice(-60)) {
        if (!Number.isFinite(item?.time)) continue;
        if (last && item.time - last > 10) point('—', null);
        point(new Date(item.time * 1000).toLocaleTimeString(), item.rate);
        last = item.time;
      }
    }
    const next = JSON.stringify([range, series]);
    if (signature === next) return;
    signature = next;
    buttons.forEach((b, i) => b.setAttribute('aria-pressed', String([0, 7, 30][i] === range)));
    const max = Math.max(1, ...series.flatMap((p) => p.values || []));
    const valid = series.filter((p) => p.values);
    if (!valid.length) {
      caption.textContent = '';
      plot.replaceChildren(E('p', { class: 'rp-help' }, _('该时段尚无有效采样')));
      return;
    }
    const chart = svg('svg', {
      viewBox: '0 0 530 130',
      preserveAspectRatio: 'none',
      role: 'img',
      'aria-label': range ? _('每日代理和直连流量') : _('最近采样的上下行合计速率')
    });
    for (let n = 0; n < 4; n++)
      chart.append(
        svg('line', {
          x1: 0,
          x2: 530,
          y1: 8 + n * 38,
          y2: 8 + n * 38,
          stroke: 'var(--imok-border)',
          'stroke-dasharray': '4 4'
        })
      );
    const x = (i) => (series.length === 1 ? 265 : 7 + (i * 516) / (series.length - 1));
    const format = (n) => bytes(n) + (range ? '' : '/s');
    function describe(p) {
      caption.textContent =
        p.label +
        '  ·  ' +
        (p.values
          ? _('代理') +
            ' ' +
            format(p.values[0]) +
            '   ' +
            _('直连') +
            ' ' +
            format(p.values[1]) +
            (p.partial ? ' · ' + _('采样不完整') : '')
          : _('缺少采样'));
    }
    for (let k = 0; k < 2; k++) {
      let line = '';
      const color = k ? 'var(--imok-direct)' : 'var(--imok-accent-text)';
      series.forEach((p, i) => {
        if (!p.values) {
          line += ' ';
          return;
        }
        const y = 122 - (111 * p.values[k]) / max;
        line += (i && series[i - 1].values ? 'L' : 'M') + x(i) + ' ' + y;
        chart.append(svg('circle', { cx: x(i), cy: y, r: range === 7 ? 3.7 : 2.4, fill: color }));
      });
      chart.append(
        svg('path', {
          d: line,
          fill: 'none',
          stroke: color,
          'vector-effect': 'non-scaling-stroke',
          'stroke-width': 2.5,
          'stroke-linejoin': 'round'
        })
      );
    }
    const step = series.length === 1 ? 530 : 516 / (series.length - 1);
    series.forEach((p, i) => {
      const cell = svg('rect', {
        x: x(i) - step / 2,
        y: 0,
        width: step,
        height: 130,
        fill: 'transparent'
      });
      for (const evt of ['pointerenter', 'click']) cell.addEventListener(evt, () => describe(p));
      chart.append(cell);
    });
    const labels = E(
      'div',
      { class: 'v3-axis' },
      series
        .filter(
          (_, i) => !i || i === series.length - 1 || range === 7 || (range === 30 && !(i % 6))
        )
        .map((p) => E('span', {}, p.label))
    );
    plot.replaceChildren(chart, labels);
    describe(valid.at(-1));
  }
  return {
    node: E('div', { class: 'v3-trend' }, [
      E('div', { class: 'v3-row' }, [
        E('strong', {}, _('流量趋势')),
        E('div', { class: 'v3-seg' }, buttons)
      ]),
      plot,
      caption
    ]),
    paint
  };
}
function dashboard({
  overview,
  feedback,
  bytes,
  base,
  ui,
  usage,
  connectionRows,
  testButton,
  powerButton,
  enabled,
  preparing
}) {
  const hero = overview.hero,
    head = hero.querySelector('.rp-hero-heading'),
    state = hero.querySelector('.rp-overview-state');
  const oldHeading = head.querySelector('h3');
  oldHeading.replaceChildren(icon('shield'));
  const summary = hero.querySelector('.rp-actions');
  const message = summary.querySelector('p');
  const status = E('div', { class: 'v3-state' }, [head.firstElementChild, message]);
  const probe = button(
    [icon('pulse'), _('联网检测')],
    () => {
      if (!testButton.disabled) {
        testButton.click();
        window.location.hash = 'imok-network-diagnostics';
      }
    },
    'btn v3-probe'
  );
  head.prepend(status);
  head.insertBefore(probe, powerButton);
  function syncSwitch() {
    const active = enabled() || preparing();
    powerButton.setAttribute('role', 'switch');
    powerButton.setAttribute('aria-checked', String(active));
    powerButton.setAttribute('aria-label', powerButton.textContent);
    powerButton.title = powerButton.textContent;
  }
  // The original handler checks setup and the request nonce. Confirmation
  // must never trigger the opposite operation after another status read.
  let approved = false;
  powerButton.addEventListener(
    'click',
    (e) => {
      if (approved) return;
      e.stopImmediatePropagation();
      const label = powerButton.textContent;
      const yes = button(
        label,
        () => {
          ui.hideModal();
          if (!powerButton.isConnected || powerButton.disabled || powerButton.textContent !== label)
            return;
          approved = true;
          try {
            powerButton.click();
          } finally {
            approved = false;
          }
        },
        'btn cbi-button cbi-button-apply'
      );
      ui.showModal(
        label,
        [
          E(
            'p',
            {},
            enabled()
              ? _('关闭会撤回接管和设备断网保护，受管设备可能恢复宽带直连。')
              : preparing()
                ? _('结束登录准备后保持关闭。')
                : _('将按已保存设置接管网络。请先确认没有其他代理服务接管相同设备。')
          ),
          E('div', { class: 'right' }, [button(_('取消'), () => ui.hideModal(), 'btn'), yes])
        ],
        'imok-dialog',
        'v3-modal'
      );
    },
    true
  );
  syncSwitch();
  const path = E('div', { class: 'v3-path' });
  const nodes = [
    ['devices', _('家庭设备'), 'cloudflare/devices'],
    ['router', _('路由器'), 'cloudflare/routing#imok-scope'],
    ['cloud', 'Cloudflare', 'cloudflare/endpoint'],
    ['globe', _('共享出口'), 'cloudflare/routing']
  ].map(([key, title, url]) => {
    const value = E('small', {}, '—');
    path.append(link(base, url, [E('span', {}, icon(key)), E('b', {}, title), value], 'v3-hop'));
    return value;
  });
  const facts = hero.querySelector('.imok-overview-facts'),
    details = hero.querySelector('.rp-stat-details');
  const fact = (k) => facts.querySelector('[data-fact="' + k + '"] dd')?.textContent || '—';
  const ip = E('span'),
    guard = E('span');
  const more = button(_('连接详情'), () => {
    const snapshot = facts.cloneNode(true);
    const detailsLink = link(base, 'overview#imok-check', _('查看实时状态'), 'v3-text');
    detailsLink.addEventListener('click', () => ui.hideModal());
    modal(ui, _('连接与生效详情'), [
      snapshot,
      E('p', {}, [details.textContent.slice(details.querySelector('summary').textContent.length)]),
      detailsLink
    ]);
  });
  const foot = E('div', { class: 'v3-foot' }, [ip, guard, summary, more]);
  head.after(path, foot);
  const chart = graph(bytes);
  const traffic = overview.traffic;
  const extra = traffic.querySelector('details');
  const metrics = traffic.querySelector('.rp-metric-grid');
  const moreMetrics = E('details', { class: 'v3-metrics' }, [
    E('summary', {}, _('上下行与累计用量'))
  ]);
  metrics.after(moreMetrics);
  for (const metric of metrics.querySelectorAll('.rp-metric-card')) {
    const heading = metric.querySelector('h3');
    const block = E('section', {}, E('strong', {}, heading.textContent));
    for (const node of Array.from(metric.children).slice(1)) block.append(node);
    moreMetrics.append(block);
  }
  const legend = traffic.querySelector('.rp-trend-heading');
  const bars = traffic.querySelector('.rp-week-chart');
  extra.append(legend, bars);
  moreMetrics.before(chart.node);
  const compact = E('div', { class: 'v3-activity' });
  const recent = E('section', { class: 'imok-panel v3-recent' }, [
    E('div', { class: 'v3-row' }, [
      E('h3', {}, _('最近动态')),
      link(base, 'overview#imok-runtime-diagnostics', _('全部记录'), 'v3-text')
    ]),
    compact
  ]);
  const grid = E('div', { class: 'v3-stats' }, [traffic, usage]);
  const panel = E('div', { class: 'v3-home-panels' }, [grid, recent]);

  overview.panels = panel;
  let key = '';
  return function (files) {
    const v = files[0],
      live = feedback.fresh(v, Date.now()) && v.state === 'running' && !v.recovering;
    const tone = state.getAttribute('data-state');
    const backup = live && v.backend === 'worker';
    const cloud = nodes[2].parentElement,
      exit = nodes[3].parentElement;
    cloud.querySelector('b').textContent = backup ? 'Workers' : 'Cloudflare';
    exit.querySelector('b').textContent = backup ? _('备用出口') : _('共享出口');
    cloud.href = base + (backup ? '/cloudflare/workers' : '/cloudflare/endpoint');
    exit.href = base + (backup ? '/cloudflare/workers#imok-worker-use' : '/cloudflare/routing');
    if (tone === 'normal') state.textContent = _('网络运行正常');
    hero.dataset.health = tone || 'unverified';
    guard.textContent = _('断网保护') + ' · ' + fact('guard');
    ip.textContent = live && v.exit_ip ? 'IP  ' + v.exit_ip : _('出口 IP 待确认');
    nodes[0].textContent = fact('scope');
    nodes[1].textContent = fact('applied');
    nodes[2].textContent = live ? fact('protocol') : _('未确认连接');
    nodes[3].textContent = fact('exit');
    syncSwitch();
    probe.disabled = testButton.disabled;
    chart.paint(files[14]);
    const rows = Array.from(connectionRows.children)
      .slice(0, 3)
      .map((e) => e.textContent);
    if (key !== JSON.stringify(rows)) {
      key = JSON.stringify(rows);
      compact.replaceChildren(
        ...rows.map((row) => {
          const [at, ...text] = row.split(' · ');
          return E('div', {}, [
            E('small', {}, [text.length ? at : '']),
            E('span', {}, [text.length ? text.join(' · ') : at])
          ]);
        })
      );
    }
  };
}

function settings(root, page, hash, base) {
  // Keep controls in the original map, so native LuCI validation, dependencies
  // and the ACL checks still see precisely the same sections after a redraw.
  const map = root.querySelector('.cbi-map');
  if (!map) return;
  const add = (el, title, active, tag) => {
    if (!el) return;
    let details = el.parentElement;
    if (!details.classList.contains('v3-fold')) {
      details = E(
        'details',
        { class: 'v3-fold ' + (tag || '') },
        E('summary', {}, [E('span', {}, title), E('small', {}, _('编辑'))])
      );
      el.before(details);
      details.append(el);
    }
    details.open = active;
  };
  if (page === 'routing') {
    const scope = hash === '#imok-scope',
      ipv6 = hash === '#imok-ipv6';
    const body = map.querySelector('#rp-center-basic > .rp-center-body');
    if (!body) return;
    const path = body.querySelector('.imok-path-panel');
    const exit = path?.querySelector('.imok-path-exit');
    if (exit && !body.querySelector('.v3-exit')) {
      const box = E('section', { class: 'imok-panel v3-exit' }, [
        E('div', { class: 'v3-row' }, [
          E('h3', {}, _('家庭共享出口')),
          link(base, 'cloudflare/routing#imok-scope', _('接管范围'), 'v3-text')
        ]),
        exit
      ]);
      body.prepend(box);
    }
    add(path, _('接管范围与分流模式'), scope, 'v3-scope');
    add(
      body.querySelector('.imok-options-panel'),
      _('直连与 IPv6 策略'),
      ipv6 || scope,
      'v3-options'
    );
    const list = body.querySelector('.imok-directory-panel');
    add(list, _('账户出口与测速'), !ipv6 && !scope, 'v3-compare');
    body.dataset.focus = scope ? 'scope' : ipv6 ? 'ipv6' : 'exit';
  } else if (page === 'account') {
    const protection = hash === '#imok-protection';
    const memory = map
      .querySelector('[id="cbi-routepilot-main-warp_memory_recovery"]')
      ?.closest('.imok-panel');
    add(memory, _('运行保护'), protection, 'v3-protection');
    const protocol = map
      .querySelector('[id="cbi-routepilot-main-warp_protocol"]')
      ?.closest('.imok-panel');
    add(protocol, _('主线路协议'), hash === '#imok-protocol', 'v3-protocol');
    const body = map.querySelector('#rp-center-advanced > .rp-center-body');
    if (body) body.dataset.focus = protection ? 'protection' : 'account';
    const login = body?.querySelector('.rp-account-guide');
    add(login, _('团队与登录'), !protection && hash !== '#imok-protocol', 'v3-login');
  } else if (page === 'dns') {
    add(
      map.querySelector(
        '.rp-center-body > .imok-panel:last-child,.rp-center-body > .v3-boot > .imok-panel'
      ),
      _('WARP 启动解析'),
      hash === '#imok-bootstrap',
      'v3-boot'
    );
  } else if (page === 'devices') {
    const usage = map.querySelector('#rp-center-devices + .imok-panel');
    if (usage) usage.classList.add('v3-usage');
  }
}
function groupStrip(page, hash, base) {
  if (page.startsWith('rules-')) {
    return E(
      'nav',
      { class: 'v3-seg v3-groups', 'aria-label': _('网站规则') },
      [
        ['manage', _('规则库')],
        ['overview', _('更新概况')],
        ['sources', _('来源与频率')],
        ['custom', _('自定义分流')]
      ].map(([id, title]) => link(base, 'rules/' + id, title, 'v3-choice', page === 'rules-' + id))
    );
  }
  if (page === 'dns' || (hash === '#imok-ipv6' && page === 'routing')) {
    return E('nav', { class: 'v3-seg v3-groups', 'aria-label': _('解析与地址') }, [
      link(
        base,
        'cloudflare/dns',
        'DNS',
        'v3-choice',
        page === 'dns' && hash !== '#imok-bootstrap'
      ),
      link(
        base,
        'cloudflare/dns#imok-bootstrap',
        _('启动解析'),
        'v3-choice',
        page === 'dns' && hash === '#imok-bootstrap'
      ),
      link(base, 'cloudflare/routing#imok-ipv6', _('IPv6 核验'), 'v3-choice', page === 'routing')
    ]);
  }
}
function prepareHome(root, base) {
  const main = root.querySelector('.imok-overview-main');
  const panels = root.querySelector('.v3-home-panels');
  if (!main || !panels) return;
  panels.querySelector('.v3-stats').prepend(main.querySelector('.rp-traffic-section'));
  main.append(panels);
  const diag = root.querySelector('#imok-network-diagnostics');
  const tests = diag.querySelector('.imok-network-tests');
  const guard = root.querySelector('#imok-guard-history');
  const history = guard.querySelector('div');
  const search = E('input', {
    type: 'search',
    placeholder: _('搜索时间、保护范围或原因'),
    'aria-label': _('筛选保护记录')
  });
  const empty = E('p', { hidden: '' }, _('没有匹配的保护记录'));
  function filter() {
    const query = search.value.trim().toLowerCase();
    let count = 0;
    for (const item of history.children) {
      item.hidden = !item.textContent.toLowerCase().includes(query);
      if (!item.hidden) count++;
    }
    empty.hidden = !query || !!count;
  }
  search.addEventListener('input', filter);
  history.before(search, empty);
  if (window.MutationObserver) new MutationObserver(filter).observe(history, { childList: true });
  tests.firstElementChild.classList.add('v3-speed-panel');
  diag
    .querySelector('.imok-web-tests')
    .append(link(base, 'cloudflare/dns', _('打开 DNS 检测'), 'v3-text'));
  tests.firstElementChild.append(
    E('div', { class: 'v3-inline' }, [
      link(base, 'cloudflare/routing#imok-compare', _('对比账户出口'), 'v3-text'),
      link(base, 'cloudflare/account#imok-comparison', _('对比连接协议'), 'v3-text')
    ])
  );
}
function saveReview(root, view, ui) {
  if (!view.handleSaveApply) return;
  const dirty = new Map();
  let revision = 0;
  const changed = (e) => {
    const field = e.target.closest('.cbi-value,[id^="cbi-routepilot-"],.cbi-section-table-row');
    if (!field) return;
    const row = field.closest('.cbi-section-table-row');
    const label =
      field.querySelector('.cbi-value-title')?.textContent ||
      field.getAttribute('data-title') ||
      _('设备策略');
    if (!dirty.size) window.addEventListener('beforeunload', warn);
    revision++;
    if (view.markDraft) view.markDraft(true);
    dirty.set(row || field, row ? _('设备策略') : label.trim());
  };
  for (const evt of ['input', 'change', 'cbi-dropdown-change']) root.addEventListener(evt, changed);
  root.addEventListener(
    'invalid',
    (event) => {
      for (let node = event.target; node && node !== root; node = node.parentElement)
        if (node.tagName === 'DETAILS') node.open = true;
    },
    true
  );
  // Same-page tabs retain the native form. Leaving the LuCI document would
  // discard it, so warn only while the user has outstanding edits.
  function warn(event) {
    if (!root.isConnected || !dirty.size) return;
    event.preventDefault();
    event.returnValue = '';
  }
  const original = view.handleSaveApply.bind(view);
  view.handleSaveApply = function () {
    const atReview = revision;
    const fields = Array.from(new Set(dirty.values()));
    const desc = fields.length
      ? fields.join('、')
      : _('将检查并提交本页配置，其他页面的未提交内容不会随本次保存。');
    const submit = button(
      _('确认保存并应用'),
      () => {
        if (!root.isConnected || submit.disabled) return;
        submit.disabled = true;
        ui.hideModal();
        if (atReview !== revision) return view.handleSaveApply();
        return Promise.resolve()
          .then(() => original())
          .then((result) => {
            if (result?.nonce && atReview === revision) {
              dirty.clear();
              if (view.markDraft) view.markDraft(false);
              view.refreshPanels?.();
              window.removeEventListener('beforeunload', warn);
            } else {
              const invalid = root.querySelector(
                '.cbi-input-invalid,.cbi-value-error,[aria-invalid="true"]'
              );
              if (invalid) {
                if (view.revealInvalid) view.revealInvalid(invalid);
                for (let node = invalid; node && node !== root; node = node.parentElement)
                  if (node.tagName === 'DETAILS') node.open = true;
              }
            }
          })
          .catch((e) => ui.addNotification(null, E('p', {}, [String(e.message || e)])));
      },
      'btn cbi-button cbi-button-apply'
    );
    ui.showModal(
      _('保存并应用'),
      [
        E('p', {}, [desc]),
        E('p', {}, _('提交本页的全部编辑，包括折叠区域。线路可能短暂重连，请以后台核对结果为准。')),
        E('div', { class: 'right' }, [button(_('继续编辑'), () => ui.hideModal(), 'btn'), submit])
      ],
      'imok-dialog',
      'v3-modal'
    );
    return Promise.resolve();
  };
}
function mount(root, { base, ui, view }) {
  if (!root?.ownerDocument?.createElementNS) return root;
  const page = root.getAttribute('data-page');
  root.classList.add('imok-v3');
  const groups = navigation();
  const nav = E(
    'nav',
    { class: 'v3-primary', 'aria-label': _('imOK 功能') },
    groups.map(([, long, short, tabs]) =>
      link(
        base,
        tabs[0][0],
        [E('span', { class: 'v3-long' }, long), E('span', { class: 'v3-short' }, short)],
        'v3-link'
      )
    )
  );
  const sub = E('div', { class: 'v3-tabs' });
  const help = button(icon('help'), () => guide(base, ui), 'v3-icon');
  help.title = _('功能索引');
  help.setAttribute('aria-label', help.title);
  const theme = button(
    icon('moon'),
    () => {
      const mode =
        root.getAttribute('data-v3-theme') ||
        document.documentElement.getAttribute('data-imok-theme');
      const value = mode === 'dark' ? 'light' : 'dark';
      root.setAttribute('data-v3-theme', value);
      document.documentElement.setAttribute('data-imok-theme', value);
      try {
        window.sessionStorage.setItem('imok.appearance', value);
      } catch {}
    },
    'v3-icon'
  );
  theme.title = _('切换明暗外观');
  theme.setAttribute('aria-label', theme.title);
  try {
    const saved = window.sessionStorage.getItem('imok.appearance');
    if (['dark', 'light'].includes(saved)) {
      root.setAttribute('data-v3-theme', saved);
      document.documentElement.setAttribute('data-imok-theme', saved);
    }
  } catch {}
  const brandLink = link(base, 'overview', [brand(), E('b', {}, 'imOK')], 'v3-brand');
  root.prepend(
    E('div', { class: 'v3-bar' }, [brandLink, nav, E('div', { class: 'v3-tools' }, [theme, help])]),
    sub
  );
  const footer = E('div', { class: 'v3-footer' }, [
    E('span', {}, 'imOK'),
    button(_('36 项功能索引'), () => guide(base, ui))
  ]);
  root.append(footer);
  if (page === 'overview') prepareHome(root, base);
  if (page === 'clients') {
    const list = root.querySelector('.imok-client-list');
    const back = button(
      _('‹　返回客户端列表'),
      () => {
        root.removeAttribute('data-client-open');
        list.querySelector('[aria-pressed=true]')?.focus();
      },
      'v3-text v3-client-back'
    );
    root.querySelector('.imok-client-workspace').before(back);
  }
  if (view.handleSaveApply) saveReview(root, view, ui);
  let lastHash;
  function show() {
    const hash = window.location.hash;
    const [i, j] = selected(page, hash);
    const [key, title, , tabs] = groups[i];
    root.dataset.section = key;
    root.dataset.item = String(j);
    Array.from(nav.children).forEach((item, index) => {
      if (i === index) item.setAttribute('aria-current', 'page');
      else item.removeAttribute('aria-current');
    });
    sub.replaceChildren();
    if (tabs.length > 1)
      sub.append(
        E(
          'nav',
          { class: 'v3-sub', 'aria-label': title },
          tabs.map(([url, label], n) => link(base, url, label, 'v3-link', j === n))
        )
      );
    const strip = groupStrip(page, hash, base);
    if (strip) sub.append(strip);
    if (page === 'overview') {
      const diag = root.querySelector('#imok-network-diagnostics'),
        events = root.querySelector('#imok-runtime-diagnostics');
      diag.open = i === 4 && (j === 1 || j === 2);
      events.open = i === 4 && j === 3 && hash !== '#imok-guard-history';
      root.querySelector('#imok-guard-history').open = hash === '#imok-guard-history';
    }
    settings(root, page, hash, base);
    requestAnimationFrame(() => {
      if (!root.isConnected || window.location.hash !== hash) return;
      if (lastHash != null && lastHash !== hash) root.scrollIntoView({ block: 'start' });
      lastHash = hash;
      focusSection(root, hash);
    });
  }
  show();
  const update = () => {
    if (!root.isConnected) {
      window.removeEventListener('hashchange', update);
      return;
    }
    show();
  };
  window.addEventListener('hashchange', update);
  // LuCI may replace the contents of a Map after a save. Reuse the newly
  // rendered field objects, never detach widgets from the Map during editing.
  const map = root.querySelector('.cbi-map');
  if (map && window.MutationObserver) {
    const observer = new MutationObserver(() => settings(root, page, window.location.hash, base));
    observer.observe(map, { childList: true });
  }
  return root;
}

function deviceTools({ devicePage, uci, base, ui, command, isCurrentView }) {
  const panel = devicePage.panel,
    grid = panel.querySelector('.imok-device-grid');
  const policies = uci.sections('routepilot', 'policy');
  const managed = policies.filter((p) => p.enabled === '1' && p.mode !== 'direct');

  const counters = E(
    'div',
    { class: 'v3-counts' },
    [
      [_('已保存策略'), policies.length],
      [_('选择接管'), managed.length],
      [_('配置断网保护'), managed.filter((p) => p.egress_guard === '1').length]
    ].map(([title, n]) => E('div', {}, [E('small', {}, title), E('strong', {}, String(n))]))
  );
  const search = E('input', {
    type: 'search',
    placeholder: _('搜索设备或 MAC 地址'),
    'aria-label': _('搜索设备或 MAC 地址')
  });
  const empty = E('p', { hidden: '' }, _('没有匹配的设备'));
  function filter() {
    const query = search.value.trim().toLowerCase();
    const rows = Array.from(grid.querySelectorAll('.cbi-section-table-row'));
    let found = false;
    for (const row of rows) {
      const fields = Array.from(row.querySelectorAll('input,select')).map((x) => x.value);
      const match = !query || [row.textContent, ...fields].join(' ').toLowerCase().includes(query);
      row.classList.toggle('v3-filtered', !match);
      found = found || match;
    }
    empty.hidden = !query || found || !rows.length;
  }
  search.addEventListener('input', filter);
  const check = button(_('保护检查'), async () => {
    check.disabled = true;
    let message;
    try {
      message = await command('guard-preflight');
    } catch (error) {
      message = error.message || _('检查未完成');
    } finally {
      check.disabled = false;
    }
    if (!isCurrentView()) return;
    const result = E('p');
    result.textContent = message;
    modal(ui, _('断网保护检查'), [result]);
  });
  const tools = E('div', { class: 'v3-row v3-device-tools' }, [
    search,
    check,
    link(base, 'cloudflare/routing#imok-scope', _('接管范围'), 'v3-text')
  ]);
  grid.before(counters, tools, empty);

  if (window.MutationObserver)
    new MutationObserver(filter).observe(grid, { childList: true, subtree: true });
}
return baseclass.extend({ mount, dashboard, deviceTools });
