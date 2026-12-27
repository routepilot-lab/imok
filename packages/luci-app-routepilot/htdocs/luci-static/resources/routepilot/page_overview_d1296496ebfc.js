'use strict';
'require baseclass';

return baseclass.extend({
  render: function (
    overviewHero,
    trafficCard,
    nodeCard,
    quickCard,
    protectionHistory,
    connectionHistory,
    versionInfo,
    diagnostics
  ) {
    return [
      E('div', { class: 'imok-overview-main' }, [overviewHero, trafficCard]),
      E('div', { class: 'imok-overview-secondary' }, [nodeCard, quickCard]),
      E('section', { class: 'cbi-section imok-technical', 'aria-label': _('技术详情') }, [
        E('h3', {}, _('详情与诊断')),
        protectionHistory,
        connectionHistory,
        diagnostics,
        versionInfo
      ])
    ];
  },
  create: function ({
    base,
    buildInfo,
    bytes,
    getCatalog,
    connectionDirectory,
    directoryLabel,
    feedback,
    page,
    powerButton,
    refreshDirectory,
    switchFeedback,
    setupGuide,
    when,
    wizardConfig,
    enabled,
    preparingToLogin
  }) {
    var overviewState = E('strong', { class: 'rp-overview-state' }, _('读取中'));
    var overviewBadge = E('span', { class: 'rp-status-badge' }, _('读取中'));
    var overviewMeta = E('p', { class: 'rp-help' }),
      overviewLine = E('p', { class: 'rp-overview-line', role: 'status', 'aria-live': 'polite' });
    var overviewFacts = {};
    var coloCities = {
      HKG: _('香港'),
      ICN: _('首尔'),
      KIX: _('大阪'),
      LAX: _('洛杉矶'),
      NRT: _('东京'),
      SEA: _('西雅图'),
      SFO: _('旧金山'),
      SIN: _('新加坡'),
      SJC: _('圣何塞'),
      TPE: _('台北')
    };
    var overviewFactsNode = E(
      'dl',
      { class: 'imok-overview-facts' },
      [
        ['tunnel', _('隧道状态')],
        ['website', _('网站检测')],
        ['exit', _('当前出口')],
        ['protocol', _('连接协议')],
        ['scope', _('接管范围')],
        ['guard', _('设备断网保护')],
        ['enabled', _('独立开关')],
        ['applied', _('配置应用')],
        ['colo', _('Cloudflare 接入数据中心（Colo）')],
        ['ipv6', _('已应用 IPv6 策略')],
        ['terminal', _('终端联网')]
      ].map(function (item) {
        var value = (overviewFacts[item[0]] = E('dd', {}, '—'));
        if (item[0] === 'tunnel') value.replaceChildren(overviewBadge);
        return E('div', { 'data-fact': item[0] }, [E('dt', {}, item[1]), value]);
      })
    );
    var overviewSummary = E('p', { class: 'rp-help', role: 'status' });
    var overviewAction = E(
      'a',
      {
        class: 'btn',
        click: function (event) {
          var hash = event.currentTarget.hash;
          if (['#imok-runtime-diagnostics', '#imok-network-diagnostics'].includes(hash)) {
            var target = event.currentTarget.ownerDocument.getElementById(hash.slice(1));
            if (target) target.open = true;
          }
        }
      },
      _('查看详情')
    );
    var overviewHero = E('section', { class: 'cbi-section rp-overview-hero' }, [
      E('div', { class: 'rp-hero-heading' }, [
        E('div', { class: 'imok-connection-heading' }, [E('h3', {}, _('连接状态')), overviewState]),
        powerButton
      ]),
      E('div', { class: 'rp-actions' }, [overviewSummary, overviewAction]),
      overviewFactsNode,
      setupGuide,
      E('details', { class: 'rp-stat-details' }, [
        E('summary', {}, _('连接详情')),
        overviewLine,
        overviewMeta
      ]),
      switchFeedback
    ]);
    var trafficRange = 'today',
      latestTraffic = null,
      trafficNote = E('p', { class: 'rp-data-note', role: 'status' }, _('正在读取流量观测…'));
    var trafficMeta = E('p', { class: 'rp-help' }),
      metricFields = {};
    var metricCards = ['proxy', 'direct'].map(function (key) {
      var value = E('strong', { class: 'rp-metric-number' }, '—');
      var fields = (metricFields[key] = {
        value: value,
        detail: E('p', { class: 'rp-help imok-traffic-note' }),
        speed: E('p', { class: 'rp-help imok-traffic-note' })
      });
      function measure(name, label) {
        fields[name] = E('strong', {}, '—');
        return E('div', {}, [E('dt', {}, label), E('dd', {}, fields[name])]);
      }
      return E('section', { class: 'cbi-section rp-metric-card rp-' + key }, [
        E('div', { class: 'rp-metric-heading' }, [
          E(
            'span',
            { class: 'rp-metric-icon', 'aria-hidden': 'true' },
            key === 'proxy' ? '↗' : '⇄'
          ),
          E('h3', {}, key === 'proxy' ? _('代理出口 · 已观测') : _('直连线路 · 已观测')),
          value
        ]),
        E('dl', { class: 'imok-traffic-context' }, [
          measure('today', _('今日')),
          measure('total', _('累计')),
          measure('up', _('↑ 上传')),
          measure('down', _('↓ 下载')),
          measure('upRate', _('上传速率')),
          measure('downRate', _('下载速率'))
        ]),
        fields.detail,
        fields.speed
      ]);
    });
    var rangeButtons = {};
    var rangeControls = E(
      'div',
      { class: 'rp-segments', role: 'group', 'aria-label': _('流量统计时段') },
      [
        ['today', _('今日')],
        ['total', _('累计')]
      ].map(function (item) {
        var b = (rangeButtons[item[0]] = E(
          'button',
          {
            class: 'btn',
            'aria-pressed': item[0] === trafficRange ? 'true' : 'false',
            click: function () {
              trafficRange = item[0];
              Object.keys(rangeButtons).forEach(function (k) {
                rangeButtons[k].setAttribute('aria-pressed', k === trafficRange ? 'true' : 'false');
              });
              updateTraffic(latestTraffic);
            }
          },
          item[1]
        ));
        return b;
      })
    );
    var weekChart = E('div', {
        class: 'rp-week-chart',
        'aria-label': _('近七天已观测流量，蓝色代理，青色直连')
      }),
      weekLegend = E('p', { class: 'rp-help' }, [
        E('span', { class: 'rp-legend-proxy' }, _('● 代理')),
        E('span', { class: 'rp-legend-direct' }, _('● 直连')),
        _(' · 缺失日期显示 —，不补零')
      ]);
    var trafficCard = E('section', { class: 'cbi-section rp-traffic-section' }, [
      E('div', { class: 'rp-hero-heading' }, [E('h3', {}, _('流量观测')), rangeControls]),
      trafficNote,
      E('div', { class: 'rp-metric-grid' }, metricCards),
      E('div', { class: 'rp-trend-heading' }, [E('strong', {}, _('近 7 天')), weekLegend]),
      weekChart,
      E('details', { class: 'rp-stat-details' }, [
        E('summary', {}, _('统计口径与采样详情')),
        trafficMeta
      ])
    ]);
    var nodeCount = E('span', { class: 'rp-group-state' }, '—'),
      nodeSummary = E('p'),
      nodeTime = E('p', { class: 'rp-help' });
    var nodeRefresh = E(
      'button',
      {
        class: 'btn',
        click: function () {
          nodeRefresh.disabled = true;
          return refreshDirectory().finally(function () {
            nodeRefresh.disabled = false;
          });
        }
      },
      _('刷新出口目录')
    );
    var nodeCard = E('section', { class: 'cbi-section imok-node-card' }, [
      E('div', { class: 'rp-hero-heading' }, [
        E('h3', {}, [_('账户出口'), nodeCount]),
        E('a', { href: base + '/cloudflare/routing' }, _('管理全部出口 →'))
      ]),
      nodeSummary,
      nodeTime,
      E('div', { class: 'rp-summary-actions' }, [nodeRefresh])
    ]);
    if (page !== 'overview')
      connectionDirectory.appendChild(
        E('details', { class: 'rp-stat-details' }, [
          E('summary', {}, _('账户目录时间与刷新')),
          nodeTime,
          nodeRefresh
        ])
      );
    var versionInfo = E('p', { class: 'rp-help' }, _('客户端版本正在读取…'));
    var runtimeNotice = E('p', { class: 'rp-help', hidden: true });
    var quickCard = E('section', { class: 'cbi-section', 'aria-label': _('快捷操作') }, [
      E(
        'div',
        { class: 'rp-quick-grid' },
        [
          ['cloudflare/routing', '↗', _('出口与分流'), _('查看当前出口和接管范围')],
          [
            'overview#imok-network-diagnostics',
            '◎',
            _('检测与测速'),
            _('测量线路速度和网站连通性')
          ],
          ['cloudflare/dns', '◇', _('DNS'), _('解析、缓存与候选测试')],
          ['cloudflare/workers', '⌁', _('Workers 备用'), _('部署、优选和独立检测')]
        ].map(function (q) {
          return E('a', { class: 'rp-quick-tile', href: base + '/' + q[0] }, [
            E('span', { class: 'rp-quick-icon', 'aria-hidden': 'true' }, q[1]),
            E('span', {}, [E('strong', {}, q[2]), E('small', {}, q[3])])
          ]);
        })
      ),
      runtimeNotice
    ]);
    function updateRuntime(info) {
      var version =
        info?.installed === true && typeof info.local_version === 'string' && info.local_version;
      versionInfo.textContent =
        'imOK ' +
        (buildInfo.package || _('版本待读取')) +
        ' · WARP ' +
        (version || _('版本未知')) +
        _(' · 仅显示本机读到的版本；是否有更新请核对官方发布记录。');
      var notice = info?.update_available
        ? _('WARP 有新版本可供检查与手动升级。')
        : info?.installed === false
          ? _('首次使用请先安装路由器的 WARP 运行环境。')
          : info?.check?.state === 'failed'
            ? _('WARP 版本检查失败，最新版本暂未确认。')
            : '';
      runtimeNotice.hidden = !notice;
      if (notice)
        runtimeNotice.replaceChildren(
          notice,
          E('a', { href: base + '/runtime' }, _(' 前往安装与更新'))
        );
      else runtimeNotice.replaceChildren();
    }
    function validTrafficCounts(v) {
      return (
        v &&
        ['proxy_up', 'proxy_down', 'direct_up', 'direct_down'].every(function (k) {
          return Number.isSafeInteger(v[k]) && v[k] >= 0;
        })
      );
    }
    var weekChartKey = null;
    function updateWeekChart(traffic) {
      var today = traffic && traffic.today;
      var end = /^\d{4}-\d{2}-\d{2}$/.test(today || '') ? Date.parse(today + 'T12:00:00Z') : NaN;
      var days = [];
      if (Number.isFinite(end) && new Date(end).toISOString().slice(0, 10) === today) {
        for (var offset = 6; offset >= 0; offset--) {
          var day = new Date(end - offset * 86400000).toISOString().slice(0, 10);
          var bucket = traffic.days && traffic.days[day],
            counts = bucket && bucket.bytes;
          days.push([
            day,
            validTrafficCounts(counts)
              ? [counts.proxy_up, counts.proxy_down, counts.direct_up, counts.direct_down]
              : null
          ]);
        }
      }
      var key = JSON.stringify(days);
      if (key === weekChartKey) return;
      var max = days.reduce(function (value, day) {
        return day[1]
          ? Math.max(
              value,
              day[1].reduce(function (a, b) {
                return a + b;
              }, 0)
            )
          : value;
      }, 1);
      var nodes = days.map(function (entry) {
        var day = entry[0],
          counts = entry[1];
        var proxy = counts ? counts[0] + counts[1] : 0,
          direct = counts ? counts[2] + counts[3] : 0;
        var bars = counts
          ? [
              E('span', { class: 'rp-bar-direct', style: 'height:' + (direct / max) * 100 + '%' }),
              E('span', { class: 'rp-bar-proxy', style: 'height:' + (proxy / max) * 100 + '%' })
            ]
          : [E('span', { class: 'rp-no-data' }, '—')];
        return E(
          'div',
          {
            class: 'rp-day',
            role: 'img',
            tabindex: '0',
            title:
              day +
              ': ' +
              (counts
                ? _('代理上传 ') +
                  bytes(counts[0]) +
                  _(' / 下载 ') +
                  bytes(counts[1]) +
                  _('；直连上传 ') +
                  bytes(counts[2]) +
                  _(' / 下载 ') +
                  bytes(counts[3])
                : _('没有采集数据')),
            'aria-label':
              day +
              ': ' +
              (counts
                ? _('代理 ') + bytes(proxy) + _('，直连 ') + bytes(direct)
                : _('没有采集数据'))
          },
          [
            E('span', { class: 'rp-day-number' }, counts ? bytes(proxy + direct) : '—'),
            E('div', { class: 'rp-day-bars', 'aria-hidden': 'true' }, bars),
            E('span', { class: 'rp-day-label' }, day.slice(5))
          ]
        );
      });
      if (!nodes.length) nodes.push(E('p', { class: 'rp-help' }, _('采集开始后显示每日趋势。')));
      weekChart.replaceChildren(...nodes);
      weekChartKey = key;
    }
    function updateTraffic(v) {
      latestTraffic = v;
      var age = v ? Date.now() / 1000 - Number(v.time) : Infinity,
        live = v && v.schema === 1 && age >= -5 && age <= 20 && v.state === 'observing';
      var limited = !v || v.offload !== 'not_detected';
      trafficNote.textContent = !live
        ? v && v.message
          ? v.message
          : !v
            ? _('尚无采集数据，不能确认当前用量。')
            : _('采集已暂停或过期；以下仅为历史观测，不是当前用量。')
        : limited
          ? _('仅统计未加速部分，可能远低于实际用量；图表与累计均为观测下限。')
          : _('观测下限，不作账单；历史可能存在采集中断。');
      trafficCard.setAttribute('data-stale', live ? 'false' : 'true');
      if (v && v.clock_synced === false)
        trafficNote.textContent += _(' 路由器时间尚未同步，新增流量暂不分配到日期。');
      var bucket = v && v.days && v.days[v.today],
        counts = trafficRange === 'total' ? v && v.total : bucket && bucket.bytes,
        valid = validTrafficCounts(counts);
      ['proxy', 'direct'].forEach(function (k) {
        var f = metricFields[k];
        var todayCounts = bucket && bucket.bytes,
          totalCounts = v && v.total;
        f.today.textContent = validTrafficCounts(todayCounts)
          ? bytes(todayCounts[k + '_up'] + todayCounts[k + '_down'])
          : '—';
        f.total.textContent = validTrafficCounts(totalCounts)
          ? bytes(totalCounts[k + '_up'] + totalCounts[k + '_down'])
          : '—';
        f.value.textContent = valid ? bytes(counts[k + '_up'] + counts[k + '_down']) : '—';
        f.up.textContent = valid ? bytes(counts[k + '_up']) : '—';
        f.down.textContent = valid ? bytes(counts[k + '_down']) : '—';
        f.detail.textContent = !valid
          ? _('此时段没有采集数据')
          : live
            ? ''
            : _('历史观测，停止于 ') + when(v.time);
        var last = v && Array.isArray(v.history) && v.history[v.history.length - 1],
          rate = live && last && last.rate,
          measured = rate && Number.isFinite(rate[k + '_down']) && Number.isFinite(rate[k + '_up']);
        f.upRate.textContent = measured ? bytes(rate[k + '_up']) + '/s' : '—';
        f.downRate.textContent = measured ? bytes(rate[k + '_down']) + '/s' : '—';
        f.speed.textContent = measured ? '' : _('当前速率：未知');
      });
      updateWeekChart(v);
      trafficMeta.textContent = v
        ? _('累计为自此时间起的观测下限：') +
          when(v.started_at) +
          _(' · 最后采样：') +
          when(v.time) +
          _(' · 路由器时区：') +
          String(v.timezone || _('未知')) +
          _(
            '。每 5 分钟保存一次，掉电可能丢失未保存部分。仅含受管 IPv4 公网转发；不含 IPv6、局域网、路由器本机和隧道封装开销。'
          ) +
          (v.gaps ? _(' 已记录不完整采样区间或边界：') + v.gaps + _(' 次。') : '') +
          (validTrafficCounts(v.unallocated) &&
          Object.keys(v.unallocated).some(function (k) {
            return v.unallocated[k] > 0;
          })
            ? _(' 有无法归属到日期的流量，仅纳入累计。')
            : '')
        : _('升级前的流量无法补算。');
    }
    function updateOverview(v, t, statusMessage, recovery) {
      var now = Date.now(),
        config = wizardConfig(),
        catalog = getCatalog(),
        fresh = feedback.fresh(v, now),
        starting =
          fresh &&
          enabled() &&
          config.nonce &&
          v?.state === 'disabled' &&
          v.applied_nonce !== config.nonce,
        recovering = fresh && v.recovering,
        running = fresh && !recovering && v.state === 'running',
        activeScope = running && enabled() && ['lan', 'devices'].includes(v.scope),
        scope = activeScope ? v.scope : config.scope,
        scopeLabel = scope === 'lan' ? _('所选局域网') : scope === 'devices' ? _('所选设备') : '',
        scopeText = scopeLabel || _('未确认'),
        activeExit = running
          ? v.backend === 'worker'
            ? v.backup_name || _('Workers 备用')
            : directoryLabel(v.exit, catalog)
          : _('当前出口未确认'),
        tone =
          starting || recovering
            ? 'warn'
            : !fresh
              ? 'unknown'
              : running && v.tunnel_status !== 'unknown'
                ? 'good'
                : v.state === 'error'
                  ? 'bad'
                  : 'warn';
      if (scopeLabel && !activeScope) scopeText += _('（已保存）');
      else if (activeScope && scope === 'devices' && Array.isArray(v.devices))
        scopeText += ' · ' + v.devices.length + _(' 条接管策略');
      overviewBadge.setAttribute('data-tone', tone);
      overviewBadge.textContent = recovering
        ? _('◷ 正在恢复连接')
        : starting
          ? _('◷ 正在启动隧道')
          : !fresh
            ? _('？ 状态未知')
            : running
              ? v.backend === 'worker'
                ? _('✓ 备用线路运行中（TCP）')
                : v.tunnel_status === 'unknown'
                  ? _('？ 客户端状态无法识别')
                  : _('✓ 隧道已连接')
              : v.state === 'error'
                ? _('! 连接故障，请查看详情')
                : v.state === 'disabled'
                  ? _('○ 已关闭')
                  : v.state === 'preparing'
                    ? _('◷ 登录准备中')
                    : _('◷ 等待连接');
      overviewLine.textContent = starting
        ? _('开启请求已保存，正在等待后台启动。')
        : !fresh
          ? _('状态已过期，当前连接未确认')
          : running
            ? (v.backend === 'worker' ? _('Workers 备用') : _('WARP 主线路')) +
              ' · ' +
              _('实际协议：') +
              (v.protocol || _('待确认')) +
              ' · ' +
              activeExit +
              ' · IP ' +
              (v.exit_ip || '—')
            : [statusMessage || v.message || _('等待连接'), recovery].filter(Boolean).join(' · ');
      overviewMeta.textContent =
        _('状态更新时间：') +
        when(v && v.time) +
        _(' · 接管范围：') +
        scopeText +
        (v && v.tunnel_warning ? ' ' + v.tunnel_warning : '') +
        (v && v.protocol_warning ? ' ' + v.protocol_warning : '') +
        (running && v.device_wait_message ? ' · ' + v.device_wait_message : '');
      var recent = catalog.available && now - catalog.read_at <= 60000,
        count = catalog.available ? catalog.networks.length : null;
      overviewFacts.enabled.textContent = enabled() ? _('已保存开启请求') : _('已保存关闭请求');
      overviewFacts.protocol.textContent = fresh && v && v.protocol ? v.protocol : _('未确认');
      var colo = running && v.backend === 'masque' && v.tunnel_status !== 'unknown' && v.warp_colo;
      overviewFacts.colo.textContent =
        typeof colo === 'string' && /^[A-Z]{3}$/.test(colo)
          ? [colo, coloCities[colo]].filter(Boolean).join(' · ')
          : running && v.backend === 'masque'
            ? _('未确认')
            : '—';
      overviewFacts.exit.textContent = activeExit;
      overviewFacts.scope.textContent = scopeText;
      overviewFacts.applied.textContent =
        fresh &&
        ['running', 'disabled', 'preparing'].indexOf(v.state) >= 0 &&
        config.nonce &&
        v.applied_nonce === config.nonce
          ? _('当前配置已确认应用')
          : _('尚未确认当前配置已应用');
      var site = feedback.wizardVerification(t, v, config, now);
      var summary = feedback.overviewSummary(
        { enabled: enabled(), nonce: config.nonce },
        v,
        site,
        now
      );
      var proxyVerification = feedback.wizardProxyVerification(t, v, config, now);
      var websiteIssue = summary.reason === 'website' || summary.reason === 'restricted';
      var directIssue = websiteIssue && proxyVerification === 'success';
      var titles = {
        normal: _('正常'),
        partial: _('部分可用'),
        unverified: _('待确认'),
        unavailable: _('不可用'),
        off: _('已关闭')
      };
      var reasons = {
        preparing: _('登录环境运行，分流已关闭'),
        disabled: _('分流开关已关闭'),
        starting: _('正在启动隧道'),
        stopping: _('关闭已提交，等待后台确认撤回接管'),
        stop_failed: _('关闭未完成，请查看运行诊断'),
        ipv6: _('IPv6 代理未就绪，IPv6 保持保护性阻断'),
        ipv6_unknown: _('IPv6 保护状态未确认'),
        stale: _('运行状态尚未确认'),
        tunnel: _('线路等待恢复'),
        devices: _('等待核对设备地址'),
        pending_devices: _('部分设备待核对地址'),
        guard: _('受保护设备等待放行'),
        apply: _('新设置等待应用'),
        unknown_tunnel: _('客户端状态待确认'),
        website: _('部分网站检测失败'),
        restricted: _('所测网站访问受限'),
        testing: _('检测中'),
        verified: _('路由器网站检测已通过'),
        not_tested: _('等待后台联网检测')
      };
      overviewState.textContent = directIssue ? _('直连检测异常') : titles[summary.state];
      overviewState.setAttribute('data-state', summary.state);
      var directIssueMessage = _('代理检测通过，直连检测有异常');
      overviewSummary.textContent = directIssue ? directIssueMessage : reasons[summary.reason];
      if (summary.reason === 'ipv6' && site === 'success')
        overviewSummary.textContent = _('IPv4 网站检测通过') + ' · ' + reasons.ipv6;
      if (websiteIssue) {
        var labels = {
          google: _('Google（代理）'),
          youtube: _('YouTube（代理）'),
          github: _('GitHub（代理）'),
          taobao: _('淘宝（直连）'),
          baidu: _('百度（直连）')
        };
        var affected = t.results
          .filter(function (item) {
            if (directIssue) return item.state === 'failed' || item.state === 'restricted';
            return item.state === (summary.reason === 'website' ? 'failed' : 'restricted');
          })
          .map(function (item) {
            return labels[item.id];
          });
        if (affected.length) overviewSummary.textContent += ' · ' + affected.join('、');
      }
      overviewAction.setAttribute('href', base + '/' + summary.page);
      overviewAction.hidden = summary.reason === 'disabled' && preparingToLogin();
      overviewAction.textContent =
        {
          preparing: _('查看主线路'),
          disabled: _('前往启用'),
          stale: _('查看运行诊断'),
          tunnel: _('查看运行诊断'),
          stopping: _('查看运行诊断'),
          stop_failed: _('查看运行诊断'),
          ipv6: _('核对 IPv6 策略'),
          ipv6_unknown: _('核对 IPv6 策略'),
          devices: _('核对设备'),
          pending_devices: _('核对设备'),
          guard: _('查看设备'),
          apply: _('查看分流'),
          unknown_tunnel: _('检查 WARP')
        }[summary.reason] || _('联网检测');
      var guardLabel = {
        off: _('未启用'),
        blocking: _('受保护设备正在等待放行'),
        ready: _('已核对保护放行条件'),
        no_targets: _('未选择受保护设备'),
        unverified: _('保护未确认，请查看连接状态')
      };
      overviewFacts.guard.textContent =
        fresh && guardLabel[v.egress_guard] ? guardLabel[v.egress_guard] : _('状态待确认');
      var modes =
        running && Array.isArray(v.devices)
          ? Array.from(
              new Set(
                v.devices.map(function (d) {
                  return d.ipv6_mode;
                })
              )
            )
          : [];
      var modeLabels = {
        block: _('按策略阻断'),
        direct: _('按策略直连'),
        proxy: _('按策略代理'),
        unmanaged: _('随设备直连')
      };
      overviewFacts.ipv6.textContent = !running
        ? _('当前未确认')
        : v.ipv6_guard === 'unverified'
          ? reasons.ipv6_unknown
          : v.ipv6_proxy_warning || v.ipv6_guard === 'blocking'
            ? reasons.ipv6
            : modes.length &&
                modes.every(function (mode) {
                  return modeLabels[mode];
                })
              ? modes
                  .map(function (mode) {
                    return modeLabels[mode];
                  })
                  .join(' / ')
              : _('当前未确认');
      overviewFacts.terminal.textContent = _('需从受管设备验证');
      if (summary.reason === 'stopping' || summary.reason === 'stop_failed') {
        overviewBadge.setAttribute('data-tone', 'warn');
        overviewBadge.textContent =
          summary.reason === 'stopping' ? _('关闭待确认') : _('关闭未完成');
      }
      nodeCount.textContent =
        count == null ? _('目录待确认') : _('共 ') + String(count) + _(' 个可选网络');
      var verified = v && v.backend === 'worker' ? 'pending' : proxyVerification,
        proof = verified === 'success',
        proofText = proof
          ? _('1 个最近检测通过')
          : verified === 'error'
            ? _('当前出口检测失败')
            : _('当前出口尚无有效检测');
      overviewFacts.website.textContent = directIssue
        ? directIssueMessage
        : site === 'success'
          ? _('近期所测网站通过')
          : site === 'error'
            ? _('所测网站存在失败')
            : site === 'warning'
              ? _('所测网站访问受限')
              : site === 'busy'
                ? _('检测中')
                : _('尚无有效检测');
      nodeSummary.textContent =
        (v && v.backend !== 'worker' ? _('当前出口：') + activeExit + ' · ' : '') +
        (v && v.backend === 'worker'
          ? _('当前运行备用线路；账户出口未接管。')
          : (fresh ? (running ? _('1 个当前连接') : _('0 个当前连接')) : _('当前连接数未知')) +
            ' · ' +
            proofText);

      nodeTime.textContent = catalog.available
        ? (recent ? _('目录读取时间：') : _('目录可能已变化，上次读取：')) +
          when(catalog.read_at / 1000) +
          (proof ? _(' · 网页检测通过时间：') + when(t.finished_at) + _('（5 分钟内有效）') : '')
        : _('目录暂不可用，请刷新；不代表账户没有出口。');
    }
    return {
      hero: overviewHero,
      traffic: trafficCard,
      nodes: nodeCard,
      quick: quickCard,
      version: versionInfo,
      update: updateOverview,
      updateRuntime,
      updateTraffic
    };
  }
});
