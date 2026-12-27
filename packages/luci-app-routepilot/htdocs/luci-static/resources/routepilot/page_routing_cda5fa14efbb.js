'use strict';
'require baseclass';

return baseclass.extend({
  ipv6ExitId: function (uci, selectedExit) {
    var selected = String(
      selectedExit || uci.get('routepilot', 'main', 'exit') || ''
    ).toLowerCase();
    if (['default', 'seoul', 'usa'].includes(selected))
      selected = String(uci.get('routepilot', 'main', 'vnet_' + selected) || '').toLowerCase();
    return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(selected)
      ? selected
      : '';
  },
  ipv6ExitMap: function (uci) {
    var raw = uci.get('routepilot', 'main', 'ipv6_proxy_exits');
    if (!raw) return {};
    var exits = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (
      !exits ||
      typeof exits !== 'object' ||
      Array.isArray(exits) ||
      Object.keys(exits).length > 8
    )
      throw Error(_('IPv6 出口核验记录无效，请先恢复有效配置。'));
    var result = {};
    Object.keys(exits).forEach(function (key) {
      var canonical = key.toLowerCase();
      if (
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(canonical) ||
        Object.hasOwn(result, canonical)
      )
        throw Error(_('IPv6 出口核验记录无效，请先恢复有效配置。'));
      result[canonical] = exits[key];
    });
    return result;
  },
  ipv6ProxyStatus: function (uci, selectedExit) {
    var selected = this.ipv6ExitId(uci, selectedExit),
      registered = false;
    try {
      var exits = this.ipv6ExitMap(uci),
        matching = Object.keys(exits).filter(function (key) {
          return key.toLowerCase() === selected;
        });
      registered =
        !!selected &&
        matching.length === 1 &&
        Array.isArray(exits[matching[0]]) &&
        exits[matching[0]].length > 0 &&
        exits[matching[0]].length <= 32 &&
        exits[matching[0]].every(function (ip) {
          return typeof ip === 'string' && ip.includes(':') && /^[0-9a-f:]{2,39}$/i.test(ip);
        });
    } catch (_) {
      // The compiler validates the complete record before enabling IPv6 forwarding.
    }
    if (uci.get('routepilot', 'main', 'backend') === 'worker')
      return {
        available: false,
        message: _('Workers 备用不支持 IPv6 代理；选择代理时，受管 IPv6 外网保持阻断。')
      };
    return {
      available: registered,
      message: registered
        ? _(
            '当前出口已登记 IPv6 核验地址。启用时仍需核对实际出口；核验失败或线路中断时阻断受管 IPv6 外网。'
          )
        : _(
            '当前出口尚未登记 IPv6 核验地址。选择代理时，受管 IPv6 外网保持阻断；切换到已核验出口后才能代理。'
          )
    };
  },
  ipv6ExpectedAddresses: function (input) {
    var entries = String(input || '')
        .trim()
        .split(/[\s,，]+/)
        .filter(Boolean),
      unique = [];
    if (entries.length > 32) throw Error(_('最多填写 32 个公网 IPv6 地址。'));
    entries.forEach(function (entry) {
      var ip = entry.toLowerCase(),
        halves = ip.split('::'),
        left = halves[0] ? halves[0].split(':') : [],
        right = halves.length === 2 && halves[1] ? halves[1].split(':') : [];
      var parts = left.concat(right);
      if (
        halves.length > 2 ||
        !parts.length ||
        !parts.every(function (part) {
          return /^[0-9a-f]{1,4}$/.test(part);
        }) ||
        (halves.length === 1 ? parts.length !== 8 : parts.length >= 8)
      )
        throw Error(_('请填写服务器的公网 IPv6 地址，不能使用网段、端口或链路本地地址。'));
      var words = left.concat(Array(8 - parts.length).fill('0'), right).map(function (part) {
        return parseInt(part, 16);
      });
      if (
        (words[0] & 0xe000) !== 0x2000 ||
        (words[0] === 0x2001 && (words[1] < 0x200 || words[1] === 0xdb8)) ||
        (words[0] === 0x3fff && words[1] < 0x1000)
      )
        throw Error(_('需要可公开路由的服务器 IPv6 地址。'));
      var canonical = words
        .map(function (word) {
          return word.toString(16);
        })
        .join(':');
      if (!unique.includes(canonical)) unique.push(canonical);
    });
    return unique;
  },
  render: function (centerGroup, panel, selectFields, badge, options) {
    var path = E('div', { class: 'imok-path-fields' }, [
      E('div', { class: 'imok-path-source' }, selectFields(['scope'])),
      E('div', { class: 'imok-path-policy' }, selectFields(['lan_mode', '_device_mode'])),
      E('div', { class: 'imok-path-exit' }, selectFields(['exit']))
    ]);
    var ipv6 = E('details', { class: 'imok-ipv6-tools' }, [
      E('summary', {}, _('IPv6 地址登记与检查')),
      ...selectFields(['_ipv6_proxy_status', '_ipv6_proxy_expected', '_ipv6_preflight'])
    ]);
    function showVerification() {
      if (options.ipv6.formvalue('main') === 'proxy') ipv6.open = true;
    }
    var mode = selectFields(['ipv6_mode']);
    if (mode.length) {
      mode[0].addEventListener('change', showVerification);
      mode[0].addEventListener('cbi-dropdown-change', showVerification);
    }
    if (options.proxy) ipv6.open = true;
    ipv6.addEventListener(
      'invalid',
      function () {
        ipv6.open = true;
      },
      true
    );
    var title = E('span', { class: 'imok-path-title' }, [E('span', {}, _('分流路径')), badge]);
    return centerGroup('basic', _('出口与分流'), '', [
      panel(
        title,
        '',
        [
          path,
          ...selectFields(['lan_interfaces']),
          E('details', { class: 'imok-routing-help' }, [
            E('summary', {}, _('分流说明')),
            ...selectFields(['_info'])
          ])
        ],
        'imok-path-panel'
      ),
      panel(
        _('出口对比'),
        '',
        [
          E('div', { class: 'imok-compare-actions rp-actions' }, [
            ...selectFields(['_discover']),
            options.allExits,
            options.cancelExits
          ]),
          ...selectFields(['_exit_directory'])
        ],
        'imok-directory-panel'
      ),
      panel(
        _('连接选项'),
        '',
        [...selectFields(['bypass_clients']), ...mode, ipv6],
        'imok-options-panel'
      )
    ]);
  },
  comparisonActions: function (networks, startComparison, stopComparison) {
    return {
      allExits: E(
        'button',
        {
          class: 'btn',
          click: function () {
            startComparison(
              'exit',
              networks()
                .filter(function (n) {
                  return !n.is_default;
                })
                .map(function (n) {
                  return n.id;
                })
            );
          }
        },
        _('全部出口测速')
      ),
      cancelExits: E('button', { class: 'btn', click: stopComparison }, _('取消测速'))
    };
  },
  directoryRows: function ({
    catalog,
    comparisonResult,
    exitHealth,
    comparisonCell,
    rateLabel,
    savedId,
    comparisonReady,
    startComparison
  }) {
    var measured = new Map(Object.entries((comparisonResult && comparisonResult.history) || {}));
    ((comparisonResult && comparisonResult.rows) || []).forEach(function (row) {
      measured.set(row.target, row);
    });
    var rows = [];
    (catalog.available ? catalog.networks : []).forEach(function (n, index) {
      var sample = measured.get(n.id);
      var complete = sample && sample.state === 'done' && sample.measurement_version === 2;
      var hasRate = complete && (sample.stable_mbps != null || sample.average_mbps != null);
      var latency =
        complete && Number.isFinite(sample.https_connect_median_ms)
          ? sample.https_connect_median_ms + ' ms'
          : '—';
      var health = exitHealth(n.id);
      var id = 'imok-measurement-' + index;
      var extra =
        sample &&
        E(
          'tr',
          { id, class: 'imok-metric-extra', hidden: true },
          E('td', { colspan: 5 }, comparisonCell(sample))
        );
      var actions = [];
      if (sample) {
        var more = E(
          'button',
          {
            class: 'btn imok-row-detail',
            type: 'button',
            'aria-controls': id,
            'aria-expanded': 'false',
            'aria-label': _('测速详情') + ' · ' + n.name,
            click: function () {
              extra.hidden = !extra.hidden;
              more.setAttribute('aria-expanded', String(!extra.hidden));
              more.textContent = extra.hidden ? _('详情') : _('收起');
            }
          },
          _('详情')
        );
        extra.hidden = true;
        actions.push(more);
      }
      if (!n.is_default)
        actions.push(
          E(
            'button',
            {
              class: 'btn',
              type: 'button',
              disabled: comparisonReady() ? null : true,
              'aria-label': _('测一下') + ' · ' + n.name,
              click: function () {
                startComparison('exit', [n.id]);
              }
            },
            _('测一下')
          )
        );
      function metric(label, content, name) {
        return E('td', { class: name }, [
          E('span', { class: 'imok-mobile-label', 'aria-hidden': 'true' }, label),
          E(
            'span',
            {
              class:
                name === 'imok-health' && n.id === savedId
                  ? 'imok-current-health'
                  : name === 'imok-throughput' && sample && sample.state !== 'done'
                    ? 'imok-measure-failed'
                    : ''
            },
            content
          )
        ]);
      }
      var name = [E('strong', {}, n.name)];
      if (n.is_default && n.name !== _('账户默认网络'))
        name.push(E('span', { class: 'imok-exit-tag' }, _('账户默认网络')));
      if (n.id === savedId)
        name.push(E('span', { class: 'imok-exit-tag imok-saved' }, _('已保存')));
      var speed = hasRate
        ? rateLabel(sample)
        : sample && sample.state !== 'done'
          ? sample.state === 'skipped'
            ? _('已跳过')
            : _('测速未完成')
          : sample && !complete
            ? _('需重新测速')
            : '—';
      rows.push(
        E('tr', { class: 'imok-metric-row' }, [
          E('th', { scope: 'row' }, name),
          metric(_('网站检测'), health, 'imok-health'),
          metric(_('建连中位数'), latency, 'imok-latency'),
          metric(_('下载速度'), speed, 'imok-throughput'),
          E('td', { class: 'imok-exit-actions' }, E('div', { class: 'rp-actions' }, actions))
        ])
      );
      if (extra) rows.push(extra);
    });
    if (!rows.length)
      rows.push(
        E(
          'tr',
          {},
          E(
            'td',
            { colspan: 5 },
            catalog.available
              ? _('账户目录中没有可选虚拟网络。')
              : _('本次未取得出口目录；不代表账户没有其他出口。')
          )
        )
      );
    return rows;
  },
  configure: function ({
    routeOptions = {},
    pageOption,
    form,
    uci,
    data,
    catalog,
    configuredExit,
    exitOptions,
    refreshDirectory,
    directoryStatus,
    allExits,
    cancelExits,
    comparisonStatus,
    comparisonOverview,
    directoryRows,
    fs
  }) {
    routeOptions.allExits = allExits;
    routeOptions.cancelExits = cancelExits;
    var o = pageOption('basic', form.ListValue, 'scope', _('接管范围'));
    o.value('devices', _('按设备选择'));
    o.value('lan', _('所选局域网'));
    o.default = 'devices';
    var enabledPolicies = uci.sections('routepilot', 'policy').filter(function (policy) {
      return policy.enabled === '1';
    });
    var scopeRender = o.renderWidget.bind(o);
    o.renderWidget = function (id, index, value) {
      var scope = this;
      return Promise.resolve(scopeRender(id, index, value)).then(function (widget) {
        var impact = E('p', { class: 'rp-help imok-scope-impact', role: 'status' });
        function update() {
          var lan = (scope.formvalue(id) || value) === 'lan';
          impact.textContent = lan
            ? enabledPolicies.length
              ? _('局域网模式将暂停以下设备的单独策略') +
                ' · ' +
                enabledPolicies
                  .map(function (policy) {
                    return policy.name || policy['.name'];
                  })
                  .join('、')
              : _('同一网络内使用统一的分流规则。')
            : _('仅启用的设备策略参与接管，共 ') + enabledPolicies.length + _(' 条。');
        }
        widget.addEventListener('change', update);
        widget.addEventListener('cbi-dropdown-change', update);
        update();
        return E('div', {}, [widget, impact]);
      });
    };
    o = pageOption(
      'basic',
      form.MultiValue,
      'lan_interfaces',
      _('局域网接口（可多选）'),
      _(
        '勾选设备所在的主网络、访客网络或 VLAN，可同时选择。Wi-Fi 与网线共用网桥时只勾选该网桥。每个接口需要一个独立 IPv4 私网网段；不会创建网络，也不会开放主网络与访客网络之间的互访。标记未启用的网络需先在路由器网络设置中开启，再启用本插件。'
      )
    );
    o.rmempty = false;
    var interfaces = data[2] || [],
      currentLAN = uci.get('routepilot', 'main', 'lan_interfaces') || [
        uci.get('routepilot', 'main', 'lan_interface') || 'br-lan'
      ];
    if (typeof currentLAN === 'string') currentLAN = currentLAN.split(/\s+/);
    o.cfgvalue = function () {
      return uci.get('routepilot', 'main', 'lan_interfaces') || currentLAN;
    };
    interfaces.forEach(function (i) {
      o.value(i.name, i.name + ' · ' + i.network + (i.up ? '' : ' · 尚未启用，请先在路由器启用'));
    });
    currentLAN.forEach(function (name) {
      if (
        !interfaces.some(function (i) {
          return i.name === name;
        })
      )
        o.value(name, name + ' · 未检测到有效网段，请核对');
    });
    o.validate = function (id, v) {
      return v && v.length && v.length <= 8 ? true : _('请选择 1–8 个 LAN 接口');
    };
    o = pageOption('basic', form.ListValue, 'lan_mode', _('分流规则'));
    o.depends('scope', 'lan');
    [
      ['bypass_cn', _('国内 IP 直连，其余代理')],
      ['global', _('全部代理')],
      ['gfw', _('仅代理名单内域名')],
      ['whitelist', _('仅直连名单内域名')]
    ].forEach(function (v) {
      o.value(v[0], v[1]);
    });
    o.default = 'bypass_cn';
    o = pageOption(
      'basic',
      form.Flag,
      'bypass_clients',
      _('Cloudflare 客户端连接直连'),
      _('避免电脑尚未关闭 Cloudflare One 时叠加隧道；关闭电脑客户端后，普通网页仍按本插件分流。')
    );
    o.depends('scope', 'lan');
    o.default = '1';
    o.rmempty = false;
    o = pageOption(
      'basic',
      form.ListValue,
      'ipv6_mode',
      _('IPv6 默认策略'),
      _(
        '代理：公网 IPv6 全部走当前主线路出口，不套用 IPv4 的国内 / 域名分流；IPv4 分流保持原设置。仅支持已登记并通过实际出口核验的主线路，其他出口和 Workers 备用保持阻断。阻断会禁止受管 IPv6 外网并过滤本插件 DNS 的 AAAA；允许直连会使用本地 IPv6，可能暴露宽带出口。不会创建 IPv6 网络。LAN 模式忽略设备表覆盖；按设备模式可单独选择。未接管设备不受影响。'
      )
    );
    o.value('block', _('阻断 IPv6（默认）'));
    o.value('proxy', _('代理 IPv6（公网全部走所选出口）'));
    o.value('direct', _('允许 IPv6 直连（绕过代理规则）'));
    o.default = 'block';
    o.rmempty = false;
    var ipv6Option = o,
      ipv6Notice = null,
      expectedOption,
      expectedDrafts = {},
      expectedExit = this.ipv6ExitId(uci, configuredExit()),
      expectedRevision = 0,
      exitRevision = 0,
      discoveryRequest = null,
      self = this;
    routeOptions.ipv6 = ipv6Option;
    routeOptions.proxy = uci.get('routepilot', 'main', 'ipv6_mode') === 'proxy';
    function draftExit() {
      return (exitOption && exitOption.formvalue('main')) || configuredExit();
    }
    function updateIpv6Notice(selectedExit, mode) {
      if (!ipv6Notice) return;
      var status = self.ipv6ProxyStatus(uci, selectedExit || draftExit());
      ipv6Notice.textContent = status.message;
      ipv6Notice.setAttribute(
        'data-tone',
        (mode || ipv6Option.formvalue('main') || uci.get('routepilot', 'main', 'ipv6_mode')) ===
          'proxy' && !status.available
          ? 'warning'
          : 'info'
      );
    }
    ipv6Option.onchange = function (event, id, mode) {
      updateIpv6Notice(null, mode);
    };
    o = pageOption('basic', form.DummyValue, '_ipv6_proxy_status', _('所选出口的 IPv6 代理'));
    o.renderWidget = function () {
      ipv6Notice = E('p', { class: 'imok-notice', role: 'status', 'aria-live': 'polite' });
      updateIpv6Notice();
      return ipv6Notice;
    };
    expectedOption = o = pageOption(
      'basic',
      form.Value,
      '_ipv6_proxy_expected',
      _('当前出口的 IPv6'),
      _(
        '可自动读取当前线路实际使用的一个公网 IPv6，也可手动填写。读取结果只填入本页，点击「保存并应用」后保存。多个地址用空格或逗号分隔；清空会移除此出口的登记，IPv6 代理保持阻断。'
      )
    );
    o.retain = true;
    o.optional = true;
    o.rmempty = false;
    o.cfgvalue = function () {
      try {
        var exits = self.ipv6ExitMap(uci),
          id = self.ipv6ExitId(uci, draftExit());
        return Array.isArray(exits[id]) ? exits[id].join(' ') : '';
      } catch (_) {
        return '';
      }
    };
    o.validate = function (id, value) {
      try {
        var addresses = self.ipv6ExpectedAddresses(value),
          selected = self.ipv6ExitId(uci, draftExit()),
          exits = self.ipv6ExitMap(uci);
        if (!selected) return addresses.length ? _('请先选择明确的账户虚拟网络出口。') : true;
        if (addresses.length && !Object.hasOwn(exits, selected) && Object.keys(exits).length >= 8)
          return _('最多登记 8 个 IPv6 代理出口。');
        var otherCount = Object.keys(exits).reduce(function (count, key) {
          return (
            count +
            (key.toLowerCase() === selected
              ? 0
              : Array.isArray(exits[key])
                ? exits[key].length
                : 33)
          );
        }, 0);
        return otherCount + addresses.length <= 32
          ? true
          : _('所有出口合计最多登记 32 个公网 IPv6 地址。');
      } catch (error) {
        return error.message;
      }
    };
    o.write = function (id, value) {
      var valid = this.validate(id, value);
      if (valid !== true) throw Error(valid);
      var exits = self.ipv6ExitMap(uci),
        selected = self.ipv6ExitId(uci, draftExit()),
        addresses = self.ipv6ExpectedAddresses(value);
      if (!selected) return;
      Object.keys(exits).forEach(function (key) {
        if (key.toLowerCase() === selected) delete exits[key];
      });
      if (addresses.length) exits[selected] = addresses;
      uci.set('routepilot', 'main', 'ipv6_proxy_exits', JSON.stringify(exits));
    };
    o.onchange = function (event, id, value) {
      expectedRevision++;
      var selected = self.ipv6ExitId(uci, draftExit());
      if (selected) expectedDrafts[selected] = value;
    };
    var renderExpected = o.renderWidget.bind(o);
    o.renderWidget = function (id, index, value) {
      return Promise.resolve(renderExpected(id, index, value)).then(function (input) {
        var result = E(
          'p',
          { class: 'rp-help', role: 'status', 'aria-live': 'polite' },
          _(
            '读取一个当前可用的出口 IPv6，不是服务器全部网卡地址；不切换线路、不保存设置，也不开启代理。'
          )
        );
        var button = E(
          'button',
          { type: 'button', class: 'btn', click: discover },
          _('自动读取当前出口 IPv6')
        );
        function fail(message) {
          var error = Error();
          error.discoveryMessage = message;
          return error;
        }
        function publicStatus() {
          return fs
            .read('/var/run/routepilot/status.json')
            .then(function (raw) {
              try {
                var status = JSON.parse(raw);
                return status && typeof status === 'object' && !Array.isArray(status) ? status : {};
              } catch (_) {
                return {};
              }
            })
            .catch(function () {
              return null;
            });
        }
        function currentProof(proof, status) {
          if (status === null) return false;
          var age = Date.now() / 1000 - status.time;
          return (
            status.state === 'running' &&
            typeof status.time === 'number' &&
            Number.isFinite(age) &&
            age >= -5 &&
            age <= 30 &&
            self.ipv6ExitId(uci, status.exit) === proof.vnet &&
            status.exit_ip === proof.ipv4 &&
            ['runtime_id', 'generation', 'applied_nonce', 'endpoint_generation', 'backend'].every(
              function (key) {
                return status[key] === proof[key];
              }
            )
          );
        }
        function discover() {
          if (discoveryRequest) return discoveryRequest;
          var saved = self.ipv6ExitId(uci, configuredExit()),
            selected = self.ipv6ExitId(uci, draftExit()),
            field = expectedOption.getUIElement && expectedOption.getUIElement(id);
          if (!saved || selected !== saved) {
            result.textContent = _('当前出口选择尚未保存，请先保存出口后再自动读取。');
            return Promise.resolve();
          }
          if (
            !field ||
            typeof field.getValue !== 'function' ||
            typeof field.setValue !== 'function'
          ) {
            result.textContent = _('地址输入框尚未就绪，请刷新页面后重试。');
            return Promise.resolve();
          }
          var beforeValue = String(field.getValue() || ''),
            addressRevision = expectedRevision,
            selectedRevision = exitRevision,
            beforeStatus;
          function unchanged() {
            return (
              saved === self.ipv6ExitId(uci, configuredExit()) &&
              selected === self.ipv6ExitId(uci, draftExit()) &&
              addressRevision === expectedRevision &&
              selectedRevision === exitRevision &&
              field === expectedOption.getUIElement(id) &&
              String(field.getValue() || '') === beforeValue
            );
          }
          button.disabled = true;
          result.textContent = _('正在读取并核对当前出口 IPv6…');
          discoveryRequest = publicStatus()
            .then(function (status) {
              beforeStatus = status;
              if (!unchanged()) throw fail(_('出口或地址输入已变化，本次读取未填入，请重试。'));
              return fs.exec('/usr/libexec/routepilot-ipv6-discover', []);
            })
            .then(function (reply) {
              var proof;
              try {
                proof = JSON.parse(reply.stdout);
              } catch (_) {
                throw fail(_('读取结果无效，尚未填写地址，请重试。'));
              }
              if (!proof || reply.code || proof.ok !== true || proof.state !== 'verified')
                throw fail(
                  proof && proof.ok === false && typeof proof.message === 'string'
                    ? proof.message.slice(0, 300)
                    : _('当前出口 IPv6 尚未核验通过，未填写地址。')
                );
              var age = Date.now() / 1000 - proof.time;
              if (
                proof.backend !== 'masque' ||
                proof.vnet !== saved ||
                !['known_address', 'cloudflare_route'].includes(proof.verification) ||
                typeof proof.time !== 'number' ||
                !Number.isFinite(age) ||
                age < -5 ||
                age > 30 ||
                typeof proof.endpoint_generation !== 'string' ||
                proof.endpoint_generation.length > 256 ||
                !['runtime_id', 'generation', 'applied_nonce'].every(function (key) {
                  return (
                    typeof proof[key] === 'string' &&
                    proof[key].length > 0 &&
                    proof[key].length <= 256
                  );
                }) ||
                typeof proof.ip !== 'string' ||
                proof.ip.length > 39 ||
                typeof proof.ipv4 !== 'string' ||
                !/^(\d{1,3}\.){3}\d{1,3}$/.test(proof.ipv4) ||
                !proof.ipv4.split('.').every(function (part) {
                  return Number(part) <= 255;
                })
              )
                throw fail(_('读取结果已过期或与当前出口不一致，未填写地址。'));
              try {
                if (self.ipv6ExpectedAddresses(proof.ip).length !== 1) throw Error();
              } catch (_) {
                throw fail(_('读取结果不是有效的公网 IPv6，未填写地址。'));
              }
              return publicStatus().then(function (afterStatus) {
                var finalAge = Date.now() / 1000 - proof.time;
                if (!unchanged()) throw fail(_('出口或地址输入已变化，本次读取未填入，请重试。'));
                if (
                  finalAge < -5 ||
                  finalAge > 30 ||
                  !currentProof(proof, beforeStatus) ||
                  !currentProof(proof, afterStatus)
                )
                  throw fail(_('当前线路已变化或状态过期，未填写地址，请重试。'));
                field.setValue(proof.ip);
                expectedDrafts[selected] = proof.ip;
                expectedRevision++;
                if (typeof field.triggerValidation === 'function') field.triggerValidation();
                result.textContent = _(
                  '已读取并填入一个当前可用的出口 IPv6。点击「保存并应用」后保存；代理开关保持原样。'
                );
              });
            })
            .catch(function (error) {
              result.textContent =
                error.discoveryMessage || _('自动读取失败，尚未填写或保存，请稍后重试。');
            })
            .finally(function () {
              discoveryRequest = null;
              button.disabled = false;
            });
          return discoveryRequest;
        }
        return E('div', {}, [input, E('div', { class: 'rp-actions' }, button), result]);
      });
    };
    o = pageOption('basic', form.DummyValue, '_ipv6_preflight', _('IPv6 代理检查'));
    o.renderWidget = function () {
      var result = E(
        'p',
        { class: 'rp-help', role: 'status', 'aria-live': 'polite' },
        _('只读检查已保存设置、IPv6 转发与故障保护，不切换线路。')
      );
      var checks = E('ul', {}),
        details = E('details', { hidden: '' }, [E('summary', {}, _('查看条件详情')), checks]);
      var button = E(
        'button',
        {
          type: 'button',
          class: 'btn',
          click: function () {
            button.disabled = true;
            result.textContent = _('正在检查 IPv6 代理条件…');
            details.hidden = true;
            checks.replaceChildren();
            return fs
              .exec('/usr/libexec/routepilot-ipv6-preflight', [])
              .then(function (reply) {
                if (reply.code) throw Error(_('IPv6 检查失败，请确认插件已完整升级后重试。'));
                var proof = JSON.parse(reply.stdout);
                if (!proof || typeof proof.message !== 'string')
                  throw Error(_('IPv6 检查结果格式无效，请重试。'));
                result.textContent = proof.message.slice(0, 1024);
                (Array.isArray(proof.checks) ? proof.checks.slice(0, 32) : []).forEach(
                  function (check) {
                    if (
                      !check ||
                      typeof check.label !== 'string' ||
                      typeof check.message !== 'string'
                    )
                      return;
                    checks.appendChild(
                      E('li', {}, check.label.slice(0, 100) + '：' + check.message.slice(0, 300))
                    );
                  }
                );
                details.hidden = checks.children.length === 0;
              })
              .catch(function (error) {
                result.textContent = String(error.message || _('IPv6 检查失败，请重试。')).slice(
                  0,
                  300
                );
              })
              .finally(function () {
                button.disabled = false;
              });
          }
        },
        _('检查 IPv6 代理条件（只读）')
      );
      return E('div', {}, [button, result, details]);
    };
    var exitOption = (o = pageOption(
      'basic',
      form.ListValue,
      'exit',
      _('主线路出口'),
      _('仅用于主线路，保存并应用后生效。')
    ));
    exitOptions(
      configuredExit(),
      {
        default: uci.get('routepilot', 'main', 'vnet_default'),
        seoul: uci.get('routepilot', 'main', 'vnet_seoul'),
        usa: uci.get('routepilot', 'main', 'vnet_usa')
      },
      catalog
    ).forEach(function (item) {
      o.value(item.value, item.label);
    });
    o.cfgvalue = function () {
      return configuredExit();
    };
    o.rmempty = false;
    o.validate = function (id, value) {
      return value ? true : _('请明确选择一个账户出口');
    };
    o.onchange = function (event, id, selectedExit) {
      exitRevision++;
      updateIpv6Notice(selectedExit);
      var field = expectedOption.getUIElement && expectedOption.getUIElement(id);
      if (field && typeof field.setValue === 'function') {
        if (expectedExit && typeof field.getValue === 'function')
          expectedDrafts[expectedExit] = field.getValue();
        var exits;
        try {
          exits = self.ipv6ExitMap(uci);
        } catch (_) {
          exits = {};
        }
        expectedExit = self.ipv6ExitId(uci, selectedExit);
        var expected = exits[expectedExit];
        field.setValue(
          Object.hasOwn(expectedDrafts, expectedExit)
            ? expectedDrafts[expectedExit]
            : Array.isArray(expected)
              ? expected.join(' ')
              : ''
        );
        if (typeof field.triggerValidation === 'function') field.triggerValidation();
      }
    };
    o = pageOption('basic', form.Button, '_discover', _('账户出口'));
    o.inputtitle = _('刷新列表');
    o.onclick = function () {
      return refreshDirectory();
    };
    o = pageOption('basic', form.DummyValue, '_exit_directory', _('目录读取与检测状态'));
    o.renderWidget = function () {
      return E('div', { class: 'imok-directory' }, [
        directoryStatus,
        comparisonStatus,
        comparisonOverview,
        E('table', { class: 'table imok-exit-table', 'aria-label': _('账户出口列表') }, [
          E(
            'thead',
            {},
            E('tr', {}, [
              E('th', { scope: 'col' }, _('账户出口')),
              E('th', { scope: 'col' }, _('网站检测')),
              E('th', { scope: 'col' }, _('建连中位数')),
              E('th', { scope: 'col' }, _('下载速度')),
              E('th', { scope: 'col' }, _('操作'))
            ])
          ),
          directoryRows
        ])
      ]);
    };
    o = pageOption('basic', form.DummyValue, '_device_mode', _('分流规则'));
    o.depends('scope', 'devices');
    o.cfgvalue = function () {
      return _('到“设备”页面，') + _('为每台设备单独设置分流规则。');
    };
    o = pageOption('basic', form.DummyValue, '_info', _('使用说明'));
    o.rawhtml = false;
    o.cfgvalue = function () {
      return _(
        '国内直连流量使用本地宽带 IP；只有代理流量使用所选出口。关闭后撤回本插件的接管规则；其他软件按其自身配置运行。'
      );
    };
    return exitOption;
  }
});
