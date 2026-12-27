'use strict';
'require baseclass';

// The workspace owns native LuCI form state and one status poll across settings pages.
var activeRender = 0,
  activeWorkspacePoll = null;

return baseclass.extend({
  render: function (data, context) {
    var {
      window,
      document,
      L,
      imokStylesheet,
      routeLeaf,
      ruleSections,
      sectionGroups,
      form,
      ui,
      fs,
      uci,
      configuredExit,
      savedExitID,
      feedback,
      readExitDirectory,
      directoryFailure,
      directoryLabel,
      ruleSectionNames,
      commitConfig,
      poll,
      pageShared,
      pageBackup,
      pageAccount,
      pageEndpoint,
      pageRouting,
      pageDevices,
      pageDns,
      pageWorkers,
      pageRules,
      pageOverview
    } = context;

    if (data && data.runtimeView) {
      this.handleSaveApply = null;
      this.handleSave = null;
      return data.runtimeView.render(
        data.runtimeData,
        L.resource(imokStylesheet),
        boundRequest,
        pageShared.when
      );
    }
    if (data && data.clientsView) {
      this.handleSaveApply = null;
      this.handleSave = null;
      return data.clientsView.render(
        data.clientsData,
        L.resource(imokStylesheet),
        boundRequest,
        pageShared.when
      );
    }
    var pages = [
      ['account', _('账户与协议'), _('登录身份与主线路连接协议')],
      ['endpoint', _('主线路入口'), _('入口选择、候选读取与定期同步')],
      ['routing', _('出口与分流'), _('设置哪些设备走代理，以及使用哪个出口')],
      ['devices', _('设备'), _('独立设备策略')],
      ['dns', 'DNS', _('解析、缓存与候选测试')],
      ['workers', 'Workers', _('手动备用的部署、转发与检测')],
      ['overview', _('总览'), _('开关与当前运行状态')],
      ['rules-overview', _('更新概况'), _('更新状态、运行版本与订阅变化')],
      ['rules-sources', _('来源与频率'), _('选择或编辑订阅地址，设置自动更新间隔')],
      ['rules-manage', _('规则管理'), _('浏览规则，维护长期保留的个人新增和排除')],
      ['rules-custom', _('自定义分流'), _('独立维护始终直连和始终代理的规则')],
      ['backup', _('备份迁移'), _('导入或导出本插件配置')]
    ];
    var leaf = routeLeaf(),
      page = pages.some(function (p) {
        return p[0] === leaf;
      })
        ? leaf
        : 'overview';
    var ruleSection = ruleSections[page],
      ruleDataPage = !!ruleSection && ruleSection !== 'custom';
    var pageInfo = pages.filter(function (p) {
        return p[0] === page;
      })[0],
      base = L.url('admin/services/routepilot'),
      renderToken = ++activeRender;
    function isCurrentView() {
      return renderToken === activeRender && routeLeaf() === page;
    }
    var pageGroup = sectionGroups[page],
      center = !!pageGroup,
      centerDeviceNode = null,
      deviceLeaseHint = null,
      centerFields = { basic: [], dns: [] },
      warpState = data[6] || null,
      exitObservation = null,
      centerReads = {},
      saveInFlight = null,
      organizationOption = null,
      centerComposed = null,
      buildInfo = data[7] || {};
    var formPage = [
      'account',
      'routing',
      'devices',
      'dns',
      'rules-sources',
      'rules-custom'
    ].includes(page);
    if (!formPage) {
      this.handleSaveApply = null;
      this.handleSave = null;
    }
    var m = (this.map = new form.Map('routepilot', '', ''));
    // Keep edits in this page's UCI model. Never stage them in rpcd's shared
    // session, where another tab or a delayed commit could pick them up.
    const atomicSave =
      /^(?:5\.(?:[3-9]|\d{2,})|6\.\d+)\./.test(buildInfo.package) || typeof m.parse === 'function';
    function formSnapshot() {
      const rows = Object.create(null);
      const clean = (row) =>
        Object.fromEntries(
          Object.entries(row || {})
            .filter(
              ([key]) => !key.startsWith('.') && !['apply_nonce', 'update_nonce'].includes(key)
            )
            .map(([key, value]) => [key, Array.isArray(value) ? value.slice() : value])
        );
      rows.main = clean(uci.get('routepilot', 'main'));
      for (const row of uci.sections('routepilot', 'policy')) rows[row['.name']] = clean(row);
      return rows;
    }
    let baseRows = atomicSave ? formSnapshot() : null;
    function formChanges(next) {
      const edits = Object.create(null);
      for (const name of new Set([...Object.keys(baseRows), ...Object.keys(next)])) {
        const from = baseRows[name],
          to = next[name];
        if (!from || !to) {
          edits[name] = [from || null, to || null];
          continue;
        }
        const changed = [...new Set([...Object.keys(from), ...Object.keys(to)])].filter(
          (key) => JSON.stringify(from[key]) !== JSON.stringify(to[key])
        );
        const select = (row) =>
          Object.fromEntries(changed.filter((key) => key in row).map((key) => [key, row[key]]));
        // A policy row can be reassigned to another device in another tab.
        // Send both snapshots. The server still merges independent field edits.
        if (changed.length) edits[name] = name === 'main' ? [select(from), select(to)] : [from, to];
      }
      return edits;
    }
    var sourcePickers = {};
    var s,
      o,
      self = this,
      hints = data[1],
      catalog = data[3] || { available: false, networks: [] };
    var panel = pageShared.panel,
      helpDetails = pageShared.helpDetails,
      bytes = pageShared.bytes,
      when = pageShared.when;
    function command(action, requestId) {
      return pageShared.command(fs, action, requestId);
    }
    function finishPage(root) {
      if (
        !formPage ||
        !root ||
        root.nodeType !== 1 ||
        typeof requestAnimationFrame !== 'function' ||
        typeof MutationObserver !== 'function'
      )
        return root;
      requestAnimationFrame(function () {
        if (!root.isConnected) return;
        var host = root.parentElement,
          owned = null;
        function mark() {
          if (!root.isConnected || !isCurrentView()) {
            if (owned && owned._imokRoot === root) {
              owned.classList.remove('imok-page-actions');
              delete owned._imokRoot;
            }
            observer.disconnect();
            return;
          }
          var actions = host.querySelector('.cbi-page-actions');
          if (actions) {
            actions.classList.add('imok-page-actions');
            actions._imokRoot = root;
            owned = actions;
          }
        }
        var observer = new MutationObserver(mark);
        observer.observe(host, { childList: true });
        mark();
      });
      return root;
    }
    function showImokModal(title, children) {
      return ui.showModal(title, children, 'imok-dialog');
    }
    function notify(msg, err) {
      ui.addNotification(
        null,
        E('p', { class: 'imok-notice', 'data-tone': err ? 'error' : 'info' }, msg),
        err ? 'error' : 'info'
      );
    }
    function guardSelections(main, policies) {
      var selected = new Set();
      if ((main.scope || 'devices') !== 'devices') return selected;
      policies.forEach(function (policy) {
        if (policy.enabled === '1' && policy.mode !== 'direct' && policy.egress_guard === '1')
          selected.add(policy['.name'] + ':' + String(policy.mac || '').toLowerCase());
      });
      return selected;
    }
    function checkIpv6BeforeSave(main, policies, savedMain) {
      var defaultMode = main.ipv6_mode || 'block';
      var requested =
        main.scope === 'lan'
          ? main.lan_mode !== 'direct' && defaultMode === 'proxy'
          : policies.some(function (policy) {
              var mode = policy.ipv6_mode;
              if (!mode || mode === 'inherit') mode = defaultMode;
              return policy.enabled === '1' && policy.mode !== 'direct' && mode === 'proxy';
            });
      if (!requested) return Promise.resolve();
      function interfaces(value) {
        var selected = value.lan_interfaces || [value.lan_interface || 'br-lan'];
        if (typeof selected === 'string') selected = selected.trim().split(/\s+/);
        return Array.isArray(selected) ? selected.slice().sort() : null;
      }
      var draftInterfaces = interfaces(main),
        savedInterfaces = interfaces(savedMain);
      if (
        !draftInterfaces ||
        !savedInterfaces ||
        JSON.stringify(draftInterfaces) !== JSON.stringify(savedInterfaces)
      )
        return Promise.reject(Error(_('请先以 IPv6 阻断模式保存接管接口，再检查 IPv6 代理条件。')));
      var failure = _('IPv6 代理条件未通过，设置尚未保存。请先运行「检查 IPv6 代理条件」。');
      return fs
        .exec('/usr/libexec/routepilot-ipv6-preflight', [])
        .then(function (reply) {
          if (reply.code) throw Error();
          var proof = JSON.parse(reply.stdout),
            required = ['forwarding', 'lan', 'offload', 'nat66'];
          if (
            !proof ||
            !['ready', 'needs_setup'].includes(proof.state) ||
            !Array.isArray(proof.checks) ||
            !required.every(function (id) {
              var checks = proof.checks.filter(function (check) {
                return check && check.id === id;
              });
              return checks.length === 1 && checks[0].ok === true;
            })
          )
            throw Error();
        })
        .catch(function () {
          throw Error(failure);
        });
    }
    function enabledPolicies(rows) {
      return rows.filter(function (row) {
        return row.enabled === '1';
      }).length;
    }
    function confirmGuardLoss(next) {
      const policies = (rows) =>
        Object.keys(rows)
          .filter((k) => k !== 'main')
          .map((k) => ({ ...rows[k], '.name': k }));
      const before = guardSelections(baseRows.main, policies(baseRows));
      const after = guardSelections(next.main, policies(next));
      const lost = [...before]
        .filter((k) => !after.has(k))
        .map((k) => {
          const id = k.split(':')[0],
            p = baseRows[id];
          return [id, String(p.mac || '').toLowerCase(), p.ip || '', p.name || ''];
        })
        .sort((a, b) => (a[0] < b[0] ? -1 : 1));
      if (lost.length) {
        const warning =
          next.main.scope === 'lan'
            ? _('切换到局域网后，以下设备的断网保护将暂停，故障时可能直连。确认继续？')
            : _('以下设备将失去断网保护，故障时可能直连。确认继续？');
        const list = lost.map(
          ([id, mac, ip, name]) => [name, ip, mac].filter(Boolean).join(' ') || id
        );
        if (!window.confirm(warning + ' ' + list.join('、'))) throw Error(_('已取消范围变更'));
      }
      return lost;
    }
    function checkGuardBeforeSave(mainEdits, id, policyEdits) {
      var main = uci.get('routepilot', 'main') || {},
        policies = uci.sections('routepilot', 'policy');
      var current = guardSelections(main, policies);
      var saved = policies.find(function (row) {
        return row['.name'] === id;
      });
      var draftPolicies = policies.map(function (row) {
        return row['.name'] === id ? Object.assign({}, row, policyEdits) : row;
      });
      if (id && !saved) draftPolicies.push(Object.assign({ '.name': id }, policyEdits));
      var draftMain = Object.assign({}, main, mainEdits),
        draft = guardSelections(draftMain, draftPolicies);
      if (
        draftMain.scope !== 'lan' &&
        enabledPolicies(draftPolicies) > 8 &&
        !(id && policyEdits && policyEdits.enabled === '0')
      )
        throw Error(_('最多同时启用 8 条设备策略，请先停用其他策略。'));
      if (
        !atomicSave &&
        draftMain.scope === 'lan' &&
        current.size &&
        main.scope !== 'lan' &&
        typeof window.confirm === 'function'
      ) {
        const affected = policies
          .filter((p) => p.enabled === '1' && p.mode !== 'direct' && p.egress_guard === '1')
          .map((p) => p.name || p.ip || p.mac)
          .join('、');
        if (
          !window.confirm(
            _('切换到局域网后，以下设备的断网保护将暂停，故障时可能直连。确认继续？') +
              ' ' +
              affected
          )
        )
          throw Error(_('已取消范围变更'));
      }
      var optingIn =
        policyEdits && policyEdits.egress_guard === '1' && (!saved || saved.egress_guard !== '1');
      var removalOnly =
        draft.size < current.size &&
        Array.from(draft).every(function (key) {
          return current.has(key);
        });
      var protection =
        optingIn || (draft.size && !removalOnly) ? command('guard-preflight') : Promise.resolve();
      return protection.then(async function () {
        if (/^[56]\./.test(buildInfo.package)) {
          const kind = id ? 'policy' : 'main';
          const fields = id
            ? ['enabled', 'ip', 'mac', 'mode', 'ipv6_mode', 'egress_guard']
            : ['scope', 'lan_mode', 'ipv6_mode', 'lan_interfaces', 'lan_interface'];
          const source = id ? Object.assign({}, saved, policyEdits) : draftMain;
          const values = Object.fromEntries(
            fields.filter((k) => source[k] != null).map((k) => [k, source[k]])
          );
          const proof = await submitInput('rules-input', 'settings-check', { kind, values });
          if (!proof.valid) throw Error(_('无法导入，请核对设置字段'));
        }
        return checkIpv6BeforeSave(draftMain, draftPolicies, main);
      });
    }
    function guardDraft(options, id, keys) {
      var draft = {};
      keys.forEach(function (key) {
        var option = options.find(function (field) {
          return field.option === key;
        });
        var value = option && option.formvalue(id);
        if (value != null) draft[key] = value;
      });
      return draft;
    }
    function checkMapBeforeSave(map, check, onError) {
      // Includes GridSection's separate editor. Preserve parse, validation,
      // callbacks and redraw without calling the shared uci.save().
      if (atomicSave && map.data) {
        const local = Object.create(map.data);
        local.save = () => Promise.resolve();
        map.data = local;
      }
      var save = map.save;
      map.save = function () {
        var args = arguments;
        return Promise.resolve()
          .then(check)
          .catch(function (error) {
            if (onError) onError(error.message);
            throw error;
          })
          .then(function () {
            return save.apply(map, args);
          });
      };
    }
    function submitInput(name, action, payload) {
      var request = boundRequest(payload);
      return fs
        .write(
          '/var/run/routepilot/requests/' + name + '-' + request.id + '.json',
          request.text,
          384
        )
        .then(function () {
          return command(action, request.token);
        })
        .then(function (raw) {
          var result = JSON.parse(raw);
          if (result.request_id !== request.id)
            throw Error(_('未收到本次请求确认，请读取当前状态后重试'));
          return result;
        });
    }
    function save() {
      return (center ? saveOrganizationOnly() : self.applySettings()).then(function (ok) {
        if (ok === false) throw Error(_('配置未保存，后续操作未执行'));
        return ok;
      });
    }
    var wizardActions = {},
      wizardCards = {},
      wizard = { active: null, pinned: false, initialized: false, advance: null };
    var wizardStatus = null,
      wizardTest = null,
      exitOption = null,
      updateWizard = function () {};
    var committedOrganization = uci.get('routepilot', 'main', 'organization') || '';
    function wizardConfig() {
      var lans =
        uci.get('routepilot', 'main', 'lan_interfaces') ||
        uci.get('routepilot', 'main', 'lan_interface') ||
        '';
      return {
        organization: committedOrganization,
        exit: configuredExit(),
        exit_id: savedExitID(configuredExit()),
        nonce: switchNonce || uci.get('routepilot', 'main', 'apply_nonce'),
        backend: uci.get('routepilot', 'main', 'backend') || 'masque',
        scope: uci.get('routepilot', 'main', 'scope') || 'devices',
        lans: (Array.isArray(lans) ? lans : String(lans).split(/\s+/)).filter(Boolean).length,
        devices: uci.sections('routepilot', 'policy').filter(function (p) {
          return p.enabled === '1' && p.mode !== 'direct';
        }).length
      };
    }
    function openWizardStep(id) {
      if (!wizardCards[id]) return;
      Object.keys(wizardCards).forEach(function (key) {
        wizardCards[key].setAttribute('data-current', key === id ? 'true' : 'false');
      });
      wizard.active = id;
    }
    function beginWizardStep(id) {
      wizard.pinned = false;
      wizard.active = id;
      wizard.advance = id;
      wizardActions[id] = {
        state: 'busy',
        started: Date.now(),
        baseline: id === 'verify' ? feedback.wizardTestToken(wizardTest) : null
      };
      updateWizard();
    }
    function failWizardStep(id) {
      var previous = wizardActions[id];
      wizardActions[id] = {
        state: 'error',
        started: Date.now(),
        baseline: previous && previous.baseline
      };
      updateWizard();
    }

    var routeOptions = {},
      routeState = E('span', { class: 'rp-group-state' });
    var directoryStatus = E('p', { role: 'status', 'aria-live': 'polite' }),
      directoryRows = E('tbody'),
      directoryPending = null,
      directoryGeneration = 0,
      registeredHere = false,
      lastDirectoryRows = null,
      comparisonResult = null,
      comparisonStarting = false;
    function comparisonBusy() {
      return (
        comparisonStarting ||
        (comparisonResult && ['queued', 'testing', 'restoring'].includes(comparisonResult.state))
      );
    }
    function comparisonLineHint() {
      if (!feedback.fresh(wizardStatus, Date.now())) return _('正在读取主线路状态。');
      if (wizardStatus.state === 'preparing')
        return _(
          '保存代理出口后，到概览点「结束登录准备」，再点「开启 imOK」。隧道连接后即可测速。'
        );
      if (
        wizardStatus.recovering ||
        wizardStatus.line_wait ||
        ['pending', 'unknown'].includes(wizardStatus.tunnel_status) ||
        ['blocking', 'unverified'].includes(wizardStatus.egress_guard)
      )
        return _('线路恢复或核验中，请稍后再测速。');
      if (wizardStatus.state !== 'running' || wizardStatus.backend !== 'masque')
        return _('请先保存代理出口，在总览开启 imOK，等 WARP 主线路连接后再测速。');
      return '';
    }
    function comparisonReady() {
      return !comparisonLineHint() && !comparisonBusy();
    }
    function startComparison(kind, targets) {
      if (!comparisonReady() || !targets.length || targets.length > 16) return;
      var maximum = Math.min(1000, 200 * targets.length);
      var seconds = Math.min(300, 60 * targets.length);
      showImokModal(_('确认线路对比测速'), [
        E(
          'p',
          {},
          _(
            '测速期间暂停受管设备的代理流量，受保护设备保持断网。测速最长 %s 秒，随后恢复已保存配置。'
          ).replace('%s', String(seconds))
        ),
        E(
          'p',
          {},
          _('最多下载 %s MB。').replace('%s', String(maximum)) +
            (targets.length > 5 ? ' ' + _('已降低每个出口的流量预算。') : '')
        ),
        E('div', { class: 'rp-actions' }, [
          E(
            'button',
            {
              class: 'btn',
              click: function () {
                ui.hideModal();
              }
            },
            _('取消')
          ),
          E(
            'button',
            {
              class: 'btn cbi-button-action',
              click: function () {
                ui.hideModal();
                comparisonStarting = true;
                refreshComparison();
                return submitInput('speed-compare-input', 'speed-compare', {
                  kind: kind,
                  targets: targets
                })
                  .then(function (response) {
                    comparisonResult = {
                      id: response.id,
                      kind: kind,
                      state: 'queued',
                      rows: [],
                      targets: targets
                    };
                  })
                  .catch(function (error) {
                    notify(error.message, true);
                  })
                  .finally(function () {
                    comparisonStarting = false;
                    refreshComparison();
                  });
              }
            },
            _('开始测速')
          )
        ])
      ]);
    }
    function comparisonCell(row) {
      if (!row) return '—';
      if (row.state !== 'done') return row.message || _('测量未完成');
      var rate = speed.rate(row);
      if (row.measurement_version === 2 && row.stop_reason === 'budget')
        rate += ' (' + _('已达测速上限') + ')';
      if (row.measurement_version === 2 && row.stop_reason === 'sample_limit')
        rate += ' (' + _('下载样本已用完') + ')';
      return [
        row.https_connect_median_ms != null
          ? _('HTTPS 建连中位数 ') + row.https_connect_median_ms + ' ms'
          : '',
        rate,
        row.region,
        row.exit_ip,
        speed.cpu(row),
        row.measured_at && when(row.measured_at),
        row.batch_state === 'config_changed' ? _('本批因设置变化中断') : ''
      ]
        .filter(Boolean)
        .join(' · ');
    }
    var comparisonStatus = E('p', { role: 'status', 'aria-live': 'polite' });
    var comparisonOverview = E('a', { href: base + '/overview', hidden: true }, _('前往总览'));
    function stopComparison() {
      return command('speed-compare-cancel').catch(function (error) {
        notify(error.message, true);
      });
    }
    var protocolComparison =
      page === 'account'
        ? pageAccount.protocolComparison({
            base,
            comparisonLineHint,
            startComparison,
            stopComparison,
            comparisonBusy,
            comparisonCell
          })
        : null;
    function refreshComparison() {
      renderDirectory();
      if (protocolComparison)
        protocolComparison.update(wizardStatus, comparisonResult, comparisonStatus.textContent);
    }
    var { allExits, cancelExits } = pageRouting.comparisonActions(
      function () {
        return catalog.networks;
      },
      startComparison,
      stopComparison
    );
    function renderDirectory() {
      var age = Date.now() - Number(catalog.read_at),
        recent = catalog.available && age >= -5000 && age <= 60000;
      updateFirstSetup();
      directoryStatus.hidden = page === 'overview' && !directoryPending && !catalog.error_code;
      directoryStatus.textContent = directoryPending
        ? _('正在读取账户出口，请稍候（最长约 18 秒）…')
        : catalog.available
          ? (!recent ? _('上次读取时间已失效，请刷新确认；') : '') +
            _('已读取 ') +
            catalog.networks.length +
            _(' 个账户网络。刷新只更新列表，不切换线路。')
          : !catalog.read_at
            ? _('尚未读取账户目录；可点击下方刷新按钮。')
            : catalog.message || _('读取失败，请重试；当前出口与配置未改动。');
      var targets = catalog.networks.filter(function (n) {
        return !n.is_default;
      });
      var lineHint = comparisonLineHint();
      comparisonOverview.hidden = !lineHint;
      allExits.disabled = !comparisonReady() || !targets.length || targets.length > 16;
      cancelExits.hidden =
        !comparisonResult || !['queued', 'testing'].includes(comparisonResult.state);
      var comparisonStates = {
        queued: _('等待主线路开始测速'),
        testing: _('线路对比测速中'),
        restoring: _('正在恢复已保存的设置'),
        done: _('测速已完成，已恢复保存的设置'),
        config_changed: _('设置已变化，已按当前设置恢复'),
        cancelled: _('已取消，已恢复保存的设置'),
        timeout: _('测速超时'),
        interrupted: _('服务重启，测速已作废'),
        error: _('测速或恢复未完成，请查看总览')
      };
      comparisonStatus.textContent = comparisonStarting
        ? _('正在提交测速')
        : comparisonResult
          ? [
              comparisonResult.executed === false
                ? _('未执行测速，当前线路未改动')
                : comparisonStates[comparisonResult.state],
              comparisonResult.index
                ? comparisonResult.index + '/' + comparisonResult.targets.length
                : '',
              comparisonResult.finished_at ? when(comparisonResult.finished_at) : ''
            ]
              .filter(Boolean)
              .join(' · ')
          : lineHint
            ? lineHint
            : targets.length > 16
              ? _('目录超过 16 个出口，请选择单个测试。')
              : '';
      var renderKey = [
        catalog.read_at,
        savedExitID(configuredExit()),
        catalog.available,
        recent,
        wizardStatus && wizardStatus.state,
        wizardStatus && wizardStatus.runtime_id,
        feedback.wizardTestToken(wizardTest),
        comparisonReady(),
        JSON.stringify(comparisonResult)
      ].join('|');
      if (renderKey === lastDirectoryRows) {
        updateWizard();
        return;
      }
      lastDirectoryRows = renderKey;
      directoryRows.replaceChildren.apply(
        directoryRows,
        pageRouting.directoryRows({
          catalog,
          comparisonResult,
          exitHealth,
          comparisonCell,
          rateLabel: function (row) {
            var stable = row.stable_mbps != null;
            return E('span', { class: 'imok-rate' }, [
              E('strong', {}, (stable ? row.stable_mbps : row.average_mbps) + ' Mbps'),
              E(
                'small',
                {},
                [
                  row.stalled_seconds >= 2 ? _('下载停顿') + ' ' + row.stalled_seconds + ' s' : row.unstable ? _('不稳定') : '',
                  stable
                    ? _('后 5 秒平均')
                    : row.short_sample
                      ? _('短样本') + ' ' + row.elapsed + ' s'
                      : _('全程平均'),
                  row.connect_attempts
                    ? _('建连') + ' ' + row.connect_successes + '/' + row.connect_attempts
                    : ''
                ]
                  .filter(Boolean)
                  .join(' · ')
              )
            ]);
          },
          savedId: savedExitID(configuredExit()),
          comparisonReady,
          startComparison
        })
      );
      updateWizard();
    }
    function refreshDirectory(force) {
      if (force) {
        directoryGeneration++;
        catalog = { available: false, networks: [], last_success_at: catalog.last_success_at };
      }
      if (directoryPending)
        return force
          ? directoryPending.then(function () {
              return refreshDirectory();
            })
          : directoryPending;
      directoryStatus.textContent = _('正在读取账户出口，请稍候（最长约 18 秒）…');
      var generation = directoryGeneration;
      var request = (directoryPending = Promise.resolve()
        .then(readExitDirectory)
        .catch(function (error) {
          return directoryFailure(error && error.error_code);
        })
        .then(function (next) {
          if (!isCurrentView() || generation !== directoryGeneration) return next;
          next.last_success_at = next.available ? next.read_at : catalog.last_success_at;
          catalog = next;
          return updateExitChoices().then(function () {
            return next;
          });
        })
        .finally(function () {
          if (directoryPending !== request) return;
          directoryPending = null;
          renderDirectory();
          if (center && isCurrentView()) updateCenter();
        }));
      renderDirectory();
      return directoryPending;
    }
    function updateExitChoices() {
      if (!isCurrentView() || page !== 'routing' || !exitOption) return Promise.resolve();
      var frame = document.getElementById('cbi-routepilot-main-exit'),
        field = frame && frame.querySelector('.cbi-value-field');
      if (!field) return Promise.resolve();
      var current = exitOption.formvalue('main');
      if (current == null) current = configuredExit();
      exitOption.keylist = [];
      exitOption.vallist = [];
      self
        .exitOptions(
          current,
          {
            default: uci.get('routepilot', 'main', 'vnet_default'),
            seoul: uci.get('routepilot', 'main', 'vnet_seoul'),
            usa: uci.get('routepilot', 'main', 'vnet_usa')
          },
          catalog
        )
        .forEach(function (item) {
          exitOption.value(item.value, item.label);
        });
      var description = field.querySelector('.cbi-value-description');
      return Promise.resolve(exitOption.renderWidget('main', 0, current)).then(function (widget) {
        if (description) field.replaceChildren(widget, description);
        else field.replaceChildren(widget);
        if (typeof exitOption.triggerValidation === 'function')
          exitOption.triggerValidation('main');
      });
    }
    function exitHealth(id) {
      var action = wizardActions.verify;
      if (action && action.state === 'error') return _('本次检测未完成，请重试');
      if (
        action &&
        action.state === 'busy' &&
        action.baseline === feedback.wizardTestToken(wizardTest)
      )
        return _('正在请求检测，等待新结果');
      var result = feedback.wizardProxyVerification(
        wizardTest,
        wizardStatus,
        wizardConfig(),
        Date.now()
      );
      if (
        !wizardStatus ||
        wizardStatus.exit !== configuredExit() ||
        id !== savedExitID(wizardStatus.exit)
      )
        return _('未检测');
      var labels = {
        success: _('检测通过'),
        error: _('检测失败'),
        warning: _('访问受限'),
        busy: _('正在检测')
      };
      return labels[result]
        ? E('span', { class: 'imok-health-result', 'data-tone': result }, labels[result])
        : _('未检测 / 旧结果已过期');
    }
    if (page === 'account' || page === 'routing') refreshComparison();
    s = m.section(form.NamedSection, 'main', 'main', pageInfo[1]);
    var mainSection = s;
    checkMapBeforeSave(m, function () {
      var draft =
        page === 'routing'
          ? guardDraft(centerFields.basic, 'main', [
              'scope',
              'lan_mode',
              'ipv6_mode',
              'lan_interfaces'
            ])
          : null;
      if (page === 'routing' || page === 'devices') return checkGuardBeforeSave(draft);
      if (page === 'dns') return dns.checkPreferences();
      if (page === 'account' && organizationOption) {
        var name = organizationOption.formvalue('main');
        if (name != null && String(name).trim().toLowerCase() !== committedOrganization)
          throw Error(_('请先单独保存组织名称，再应用协议设置。'));
      }
    });
    function pageOption(tab) {
      var option = s.option.apply(s, Array.prototype.slice.call(arguments, 1));
      option.routepilotPage = tab;
      if (center) option.retain = true;
      if (centerFields[tab] && !String(option.option || '').startsWith('warp_dns_'))
        centerFields[tab].push(option);
      return option;
    }
    function sourcePresetField(option, kind) {
      var render = option.renderWidget.bind(option);
      option.renderWidget = function (section, index, value) {
        return Promise.resolve(render(section, index, value)).then(function (widget) {
          var select = E(
              'select',
              {
                class: 'cbi-input-select',
                'aria-label':
                  {
                    china: '中国 IP',
                    china_domains: '中国域名',
                    gfw: '代理域名',
                    whitelist: '直连域名'
                  }[kind] + _('订阅预设')
              },
              [E('option', { value: 'custom' }, _('自定义地址 / 保留当前地址'))]
            ),
            downloaded = E('p', { class: 'rp-help' }, _('正在读取已下载版本的来源…'));
          var saved = E(
              'p',
              { class: 'rp-help' },
              _('当前已保存地址：') + String(value || _('未设置'))
            ),
            address = E(
              'span',
              { class: 'rp-url-preview', 'aria-hidden': 'true' },
              String(value || '')
            ),
            summary = E('summary', {}, _('正在读取已下载版本的来源…')),
            picker = (sourcePickers[kind] = {
              describe: function (draft) {
                address.textContent = draft;
                var same = picker.savedUrl && picker.savedUrl === picker.downloadedUrl;
                summary.textContent =
                  draft !== picker.savedUrl
                    ? _('地址有未保存的修改')
                    : !picker.downloadedUrl
                      ? _('查看来源记录')
                      : same
                        ? _('已保存地址与下载来源一致')
                        : _('已保存地址与下载来源不同');
                summary.setAttribute(
                  'data-match',
                  same && draft === picker.savedUrl ? 'yes' : 'no'
                );
              },
              savedUrl: String(value || ''),
              option: option,
              widget: widget,
              select: select,
              downloaded: downloaded,
              saved: saved,
              initial: value,
              presets: []
            });
          select.value = 'custom';
          select.addEventListener('change', function () {
            picker.touched = true;
            picker.manual = select.value === 'custom';
            select.setAttribute('data-selected', picker.manual ? 'custom' : 'preset');
            var preset = picker.presets.filter(function (p) {
              return p.id === select.value;
            })[0];
            if (!preset) return;
            picker.describe(preset.url);
            var element =
              typeof option.getUIElement === 'function' ? option.getUIElement(section) : null;
            if (element && typeof element.setValue === 'function') element.setValue(preset.url);
            else input.value = preset.url;
            if (typeof option.triggerValidation === 'function') option.triggerValidation(section);
          });
          var input = (picker.input = widget.querySelector('input') || widget);
          input.setAttribute('aria-label', _('订阅地址'));
          input.setAttribute('spellcheck', 'false');
          widget.addEventListener('input', function () {
            picker.describe(input.value);
            picker.touched = true;
            picker.manual = true;
            select.value = 'custom';
            select.setAttribute('data-selected', 'custom');
          });
          rules.refreshSourcePickers();
          return E('div', { class: 'rp-rule-source-field' }, [
            E('label', { class: 'rp-cloud-field' }, [E('span', {}, _('可选来源')), select]),
            E('label', { class: 'rp-source-address' }, [
              E('span', {}, _('订阅地址')),
              E('span', { class: 'rp-url-input' }, [widget, address])
            ]),
            E('details', { class: 'rp-source-record' }, [summary, saved, downloaded])
          ]);
        });
      };
    }
    // The top-level switch commits only its own power state, never unsaved form edits.
    organizationOption = pageAccount.configure({
      pageOption,
      form,
      uci,
      ui,
      fs,
      feedback,
      command,
      notify,
      save,
      submitInput,
      beginWizardStep,
      failWizardStep,
      openWizardStep,
      refreshDirectory,
      showImokModal,
      wizardActions,
      getCatalog: function () {
        return catalog;
      },
      invalidateDirectory: function () {
        directoryGeneration++;
      },
      refreshWizard: function () {
        updateWizard();
      },
      markRegistered: function () {
        registeredHere = true;
        updateFirstSetup();
      }
    });
    exitOption = pageRouting.configure({
      routeOptions,
      pageOption,
      form,
      uci,
      data,
      catalog,
      configuredExit,
      exitOptions: self.exitOptions.bind(self),
      refreshDirectory,
      directoryStatus,
      allExits,
      cancelExits,
      comparisonStatus,
      comparisonOverview,
      directoryRows,
      fs
    });
    var dnsFields = pageDns.configure({ pageOption, form, center });
    var dnsDraft =
      page === 'dns' && pageDns.rememberServerDraft(window, dnsFields, uci, isCurrentView);
    var dns = pageDns.create({
      ...dnsFields,
      serverDraft: dnsDraft,
      base,
      command,
      feedback,
      notify,
      showImokModal,
      submitInput,
      uci,
      ui,
      when,
      getStatus: function () {
        return wizardStatus;
      }
    });
    var speed = pageDns.createSpeed({ bytes, command, feedback, showImokModal, ui, when });
    [
      ['custom_direct_domains', _('始终直连域名'), 'hostname'],
      ['custom_proxy_domains', _('始终代理域名'), 'hostname'],
      ['custom_direct_ips', _('始终直连 IPv4/CIDR'), 'or(ip4addr,cidr4)'],
      ['custom_proxy_ips', _('始终代理 IPv4/CIDR'), 'or(ip4addr,cidr4)']
    ].forEach(function (v) {
      o = pageOption('rules-custom', form.DynamicList, v[0], v[1]);
      o.datatype = v[2];
    });
    [
      ['china_url', _('中国 IP 规则')],
      ['china_domains_url', _('中国域名规则')],
      ['gfw_url', _('代理域名名单')],
      ['whitelist_url', _('直连域名名单')]
    ].forEach(function (v) {
      o = pageOption(
        'rules-sources',
        form.Value,
        v[0],
        v[1],
        _(
          '可信 HTTPS 名单；支持普通域名、domain:、full:。regexp 条目跳过并记录，不执行脚本或编码订阅。'
        )
      );
      o.validate = function (id, v) {
        return !v || /^https:\/\/[^\s]+$/.test(v) ? true : _('必须使用 HTTPS');
      };
      sourcePresetField(o, v[0].replace('_url', ''));
    });
    o = pageOption('rules-sources', form.Value, 'update_hours', _('自动更新间隔（小时）'));
    o.datatype = 'range(1,720)';
    o.default = '168';
    var policySection = pageDevices.configure({
      m,
      form,
      uci,
      hints,
      interfaces: data[2],
      ui,
      checkMapBeforeSave,
      checkGuardBeforeSave,
      guardDraft,
      ipv6ProxyStatus: function () {
        return pageRouting.ipv6ProxyStatus(uci, configuredExit());
      }
    });
    if (page === 'account') {
      var originalSectionRender = mainSection.render.bind(mainSection);
      mainSection.render = function () {
        return originalSectionRender.apply(null, arguments).then(function (node) {
          var guide = pageAccount.setupGuide(node, {
            base,
            document,
            uci,
            feedback,
            pageShared,
            wizard,
            wizardActions,
            wizardCards,
            wizardConfig,
            openWizardStep,
            beginWizardStep,
            failWizardStep,
            notify,
            save,
            refreshDirectory,
            readState: function () {
              return {
                catalog,
                directoryPending,
                registeredHere,
                setupRuntime,
                setupRuntimePending,
                setupRuntimeUnavailable,
                committedOrganization,
                wizardStatus,
                wizardTest
              };
            }
          });
          updateWizard = guide.update;
          updateWizard();
          node.appendChild(guide.element);
          return node;
        });
      };
    }
    mainSection.children = mainSection.children.filter(function (o) {
      return center ? o.routepilotPage === pageGroup : o.routepilotPage === page;
    });
    if (page === 'devices') {
      var renderDevices = policySection.render.bind(policySection);
      policySection.render = function () {
        return renderDevices.apply(null, arguments).then(function (node) {
          centerDeviceNode = node;
          return node;
        });
      };
    }
    m.children = page === 'devices' ? [policySection] : formPage ? [mainSection] : [];
    var status = E('p', { role: 'status', 'aria-live': 'polite' }, _('正在读取实际运行状态…'));
    var rulesProgress = E('p', {}, _('正在读取规则状态…')),
      rulesTime = E('p'),
      rulesCounts = E('div'),
      lastRule = null;
    var testsInfo = E('p', {}, _('从路由器检测代理和直连网站。'));
    var testCells = {},
      testNames = {
        google: 'Google',
        youtube: 'YouTube',
        github: 'GitHub',
        taobao: '淘宝',
        baidu: '百度'
      };
    var testRows = Object.keys(testNames).map(function (k) {
      var result = E('td', {}, _('未检测')),
        delay = E('td', {}, '—');
      testCells[k] = { result: result, delay: delay };
      return E('tr', {}, [
        E('td', {}, testNames[k]),
        E('td', {}, k === 'taobao' || k === 'baidu' ? _('国内直连') : _('当前代理出口')),
        result,
        delay
      ]);
    });
    var testButton = E(
      'button',
      {
        class: 'btn',
        click: function () {
          if (
            center &&
            (!feedback.fresh(wizardStatus, Date.now()) || wizardStatus.state !== 'running')
          ) {
            notify(_('请先在总览手动开启，并等待主线路已连接后再检测。'), true);
            return;
          }
          testButton.disabled = true;
          testsInfo.textContent = _('正在检测，最长约 10 秒…');
          Object.keys(testCells).forEach(function (k) {
            testCells[k].result.textContent = _('检测中…');
            testCells[k].delay.textContent = '—';
          });
          command('test').catch(function (e) {
            testsInfo.textContent = e.message;
            testButton.disabled = false;
          });
        }
      },
      _('一键检测全部')
    );
    var switchEnabled = uci.get('routepilot', 'main', 'enabled') === '1',
      switchPreparing = uci.get('routepilot', 'main', 'preparing') === '1',
      switchNonce = null,
      switchPending = null;
    var savedSetup = wizardConfig();
    var setupSummary = E('summary', {});
    var setupFold = E('details', { class: 'imok-setup-fold' }, [setupSummary]);
    var setupGuide = E('section', {
      class: 'imok-panel imok-first-setup',
      'aria-label': _('首次设置')
    });
    var setupObserve = E(
      'button',
      {
        class: 'btn',
        type: 'button',
        click: function () {
          return centerRead('exit-observe');
        }
      },
      _('检测实际出口地区')
    );
    var preparedExit = null,
      preparedSnapshotRead = false;
    function finishPreparedExit(message, error) {
      preparedExit.pending = false;
      preparedExit.message = message;
      preparedExit.error = error;
      preparedExit.finished = Date.now();
      if (isCurrentView()) updateFirstSetup();
    }
    function updatePreparedExit(result) {
      var now = Date.now();
      var age = now - Number(result?.time) * 1000;
      var matches =
        result &&
        typeof result.request_id === 'string' &&
        result.nonce === savedSetup.nonce &&
        result.exit_id === savedSetup.exit_id &&
        age >= -5000 &&
        age <= 300000;
      if (!preparedExit && matches) {
        var pending = result.state === 'queued' || result.state === 'running';
        if ((pending && age <= 60000) || ['done', 'failed'].includes(result.state)) {
          preparedExit = {
            id: result.request_id,
            pending: true,
            nonce: result.nonce,
            started: pending ? Number(result.time) * 1000 : now
          };
        }
      }
      if (!preparedExit || !preparedExit.pending || !preparedExit.id) return;
      if (matches && result.request_id === preparedExit.id && result.state === 'failed') {
        finishPreparedExit(
          _('WARP 出口检测未完成：') + (result.message || _('请检查 WARP 登录环境后重试。')),
          true
        );
      } else if (matches && result.request_id === preparedExit.id && result.state === 'done') {
        if (
          typeof result.ip !== 'string' ||
          !/^\d{1,3}(\.\d{1,3}){3}$/.test(result.ip) ||
          !/^[A-Z]{2}$/.test(result.country) ||
          !['MASQUE', 'WireGuard'].includes(result.protocol)
        ) {
          finishPreparedExit(_('未收到有效的 WARP 出口检测结果。'), true);
          return;
        }
        finishPreparedExit(
          _('路由器 WARP 检测通过：%s · %s · %s。局域网设备尚未接管，也未参与检测。')
            .replace('%s', countryName(result.country))
            .replace('%s', result.ip)
            .replace('%s', result.protocol),
          false
        );
      } else if (now - preparedExit.started > 60000) {
        finishPreparedExit(_('WARP 出口检测尚未返回确认结果，请检查状态后重试。'), true);
      }
    }
    var setupPreparedTest = E(
      'button',
      {
        class: 'btn',
        type: 'button',
        click: function () {
          if (setupPreparedTest.disabled || (preparedExit && preparedExit.pending)) return;
          preparedExit = {
            id: null,
            pending: true,
            message: '',
            error: false,
            nonce: savedSetup.nonce,
            started: Date.now()
          };
          updateFirstSetup();
          return command('prepared-exit-test')
            .then(function (raw) {
              var result = JSON.parse(raw);
              if (
                !result ||
                result.state !== 'submitted' ||
                typeof result.request_id !== 'string' ||
                !result.request_id
              )
                throw Error(_('未收到有效的 WARP 出口检测请求。'));
              preparedExit.id = result.request_id;
            })
            .catch(function (e) {
              finishPreparedExit(_('WARP 出口检测未完成：') + e.message, true);
            });
        }
      },
      _('仅检测路由器 WARP 出口')
    );
    var lastSetupView = '';
    var setupStage,
      setupReason,
      setupHint,
      setupRuntime = null,
      setupRuntimePending = !!data.runtimeRead,
      setupRuntimeUnavailable = false,
      setupRendered = false,
      initialAccountRead = false;
    function acceptSetupRuntime(runtime) {
      if (!isCurrentView()) return;
      setupRuntimePending = false;
      setupRuntime = runtime;
      setupRuntimeUnavailable = !runtime;
      if (page === 'overview') overview.updateRuntime(runtime);
      if (center) updateCenter();
      updateFirstSetup();
      updateWizard();
      startInitialAccountRead();
    }
    function retrySetupRuntime() {
      if (!data.refreshRuntime || setupRuntimePending) return;
      setupRuntimePending = true;
      updateFirstSetup();
      updateWizard();
      return data.refreshRuntime().then(acceptSetupRuntime);
    }
    function startInitialAccountRead() {
      if (!setupRendered || initialAccountRead || !isCurrentView()) return;
      if (!['overview', 'account', 'routing'].includes(page)) return;
      if (!switchEnabled) {
        if (
          setupRuntimePending ||
          setupRuntimeUnavailable ||
          (setupRuntime &&
            (setupRuntime.installed === false ||
              setupRuntime.recovery_required ||
              setupRuntime.registration_files_present === false)) ||
          !feedback.fresh(wizardStatus, Date.now()) ||
          !['preparing', 'running'].includes(wizardStatus.state)
        )
          return;
      }
      initialAccountRead = true;
      if (!directoryPending && (switchEnabled || !catalog.read_at)) refreshDirectory();
      if (page === 'account') centerRead('warp-info');
    }
    function updateFirstSetup() {
      if (!setupGuide || !['overview', 'account', 'routing', 'devices', 'endpoint'].includes(page))
        return;
      var now = Date.now();
      var age = now - Number(catalog.read_at);
      var catalogFresh = catalog.available && age >= -5000 && age <= 60000;
      var registered = registeredHere || catalog.available || !!catalog.last_success_at;
      var config = {
        ...savedSetup,
        nonce: switchNonce || savedSetup.nonce,
        enabled: switchEnabled,
        preparing: preparingToLogin()
      };
      var next = feedback.firstSetup({
        config,
        status: wizardStatus,
        registered,
        runtime: setupRuntime,
        runtimePending: setupRuntimePending,
        runtimeUnavailable: setupRuntimeUnavailable,
        networks: catalogFresh ? catalog.networks : null,
        registrationCompleted: registeredHere,
        directoryChecked: !!catalog.read_at,
        directoryPending: !!directoryPending,
        directoryExpired: catalog.available && !catalogFresh,
        now
      });
      var currentStep = ['install', 'account', 'routing', 'power', 'checks'].indexOf(
        next.stage === 'connecting' ? 'power' : next.stage
      );
      var matchedStatus =
        config.nonce &&
        feedback.fresh(wizardStatus, now) &&
        (wizardStatus.applied_nonce === config.nonce ||
          wizardStatus.attempted_nonce === config.nonce);
      var statusMessage =
        matchedStatus && ['error', 'waiting_devices'].includes(wizardStatus.state)
          ? wizardStatus.message || ''
          : '';
      var observed = next.stage === 'checks' && observationCurrent(exitObservation, wizardStatus);
      var canShowPreparedTest =
        page === 'overview' &&
        config.preparing &&
        (next.stage === 'power' || next.reason === 'devices') &&
        /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(config.exit_id || '');
      var preparedPending = !!(preparedExit && preparedExit.pending);
      var canRunPreparedTest =
        canShowPreparedTest &&
        feedback.fresh(wizardStatus, now) &&
        wizardStatus.state === 'preparing' &&
        !switchPending &&
        !preparedPending;
      var preparedMessage =
        canShowPreparedTest &&
        preparedExit &&
        preparedExit.nonce === savedSetup.nonce &&
        now - preparedExit.finished <= 300000
          ? preparedExit.message
          : '';
      var viewKey = [
        next.stage,
        next.reason,
        registered,
        statusMessage,
        !!switchPending,
        setupRuntime && setupRuntime.installed,
        setupRuntimePending,
        catalogFresh ? catalog.networks.length : null,
        observed ? exitObservation.time : null,
        next.stage === 'checks' && !!centerReads['exit-observe'],
        canRunPreparedTest,
        canShowPreparedTest && preparedPending,
        preparedMessage
      ].join('|');
      if (viewKey === lastSetupView) return;
      lastSetupView = viewKey;
      setupStage = next.stage;
      setupReason = next.reason;
      setupGuide.setAttribute('data-setup-stage', next.stage);

      var hint = {
        install: _(
          '到「系统维护 → 安装与更新」检查路由器环境、安装状态和版本。显示「WARP 已安装」后，再登录 Cloudflare。'
        ),
        runtime_check: _('正在检查 WARP 安装状态。'),
        runtime_unavailable: _(
          '暂时无法确认 WARP 安装状态。请到「系统维护 → 安装与更新」刷新本机状态，再继续设置。'
        ),
        runtime_review: _(
          '检测到 WARP 文件或未完成的维护。请到「系统维护 → 安装与更新」核对状态。'
        ),
        registration: _(
          '到「家庭线路 → 主线路 → 账户管理」准备登录环境，用团队允许的邮箱注册。完成后会读取账户出口。'
        ),
        account_check: _(
          '本机已有注册资料。到「家庭线路 → 主线路 → 账户管理」准备登录环境并检查账户，确认能读取出口。'
        ),
        catalog_pending: _('路由器已注册，正在读取账户出口。'),
        catalog_failed: _(
          '路由器已注册，暂时无法读取出口。请在「家庭线路 → 主线路 → 账户管理」重新检查账户。'
        ),
        catalog_expired: _('路由器已注册。上次的出口列表已过期，请重新读取出口。'),
        catalog_empty: _('账户目录已读取，但没有返回可选网络。请核对团队及 Cloudflare 出口配置。'),
        settings: _(
          '在「家庭线路 → 共享出口」保存代理出口，再到「设备与分流 → 接管范围」保存范围。'
        ),
        exit_unavailable: _(
          '已保存的出口不在本次账户目录中。请到「家庭线路 → 共享出口」重新选择。'
        ),
        devices: _(
          '当前为「按设备选择」。到「设备与分流 → 设备策略」启用至少一台需要代理的设备，再点「保存并应用」。'
        ),
        preparing: _('出口与接管范围已保存。到概览点「结束登录准备」，然后点「开启 imOK」。'),
        off: _('出口与接管范围已保存。到概览点「开启 imOK」，等待隧道连接。'),
        failed: _('主线路连接失败，请查看运行反馈。'),
        waiting_devices: _('尚未核对到可接管的设备，请检查设备是否在线及其地址。'),
        backup: _('当前运行的是 Workers 备用线路。WARP 主线路连接后可继续检测。'),
        waiting: _('imOK 已开启，正在等待本次配置应用和 WARP 隧道连接。'),
        unavailable: _('imOK 已开启，暂未取得最新运行状态。'),
        connected: _(
          'WARP 已连接。先检测实际出口地区，再用已接管的设备打开网页。DNS 和测速可按需检查。'
        )
      }[next.reason];
      if (next.stage === 'power' && switchPending) hint = _('正在等待开关状态确认。');
      else if (canShowPreparedTest && next.reason === 'preparing')
        hint = _(
          '出口与接管范围已保存。可以先仅检测路由器 WARP 出口。准备好接管设备后，结束登录准备，再开启 imOK。'
        );
      if (
        next.stage === 'routing' &&
        next.reason === 'settings' &&
        catalogFresh &&
        catalog.networks.length
      )
        hint = _(
          '已读取 %s 个账户网络，连通性待验证。选择出口和接管范围后，点击「保存并应用」。'
        ).replace('%s', String(catalog.networks.length));
      setupHint = hint;
      var actions = {
        install: [['runtime', _('前往安装与更新')]],
        account: [['cloudflare/account', _('前往主线路')]],
        routing: [['cloudflare/routing', _('前往共享出口')]],
        power: [['overview#imok-power', _('前往总览')]],
        connecting: [['overview#imok-power', _('查看连接状态')]],
        checks: [
          ['overview#imok-network-diagnostics', _('前往检测与测速')],
          ['cloudflare/dns', _('前往 DNS 检测')]
        ]
      }[next.stage];
      if (page === 'account' && next.reason === 'catalog_expired') actions = [];
      if (next.reason === 'devices' || next.reason === 'waiting_devices')
        actions = [['cloudflare/devices', _('前往设备')]].concat(actions);
      var steps = [
        _('安装并检查 WARP'),
        _('登录并读取 Cloudflare 出口'),
        _('保存出口与接管范围'),
        _('开启 imOK'),
        _('核对实际出口与联网')
      ];
      var children = [
        E('h3', {}, _('首次设置')),
        E(
          'ol',
          { class: 'imok-setup-steps' },
          steps.map(function (label, index) {
            var current = index === currentStep;
            var complete =
              index < currentStep &&
              (index !== 0 ||
                (setupRuntime && setupRuntime.installed) ||
                next.stage === 'checks') &&
              (index !== 1 || registered || next.stage === 'checks');
            return E('li', { 'aria-current': current ? 'step' : null }, [
              current ? E('strong', {}, label) : label,
              complete ? _(' · 已完成') : ''
            ]);
          })
        ),
        E('p', { class: 'rp-help', role: 'status' }, hint)
      ];
      if (statusMessage) children.push(E('p', { class: 'rp-help' }, statusMessage));
      if (observed)
        children.push(
          E(
            'p',
            { class: 'rp-help', role: 'status' },
            _('路由器本次观测：%s · %s。请用受管设备确认实际联网。')
              .replace('%s', countryName(exitObservation.country))
              .replace('%s', exitObservation.ip)
          )
        );
      if (preparedMessage)
        children.push(
          E(
            'p',
            { class: 'rp-help', role: preparedExit.error ? 'alert' : 'status' },
            preparedMessage
          )
        );
      if (canShowPreparedTest && next.reason === 'devices')
        children.push(
          E('p', { class: 'rp-help' }, _('可先检测已保存的 WARP 出口，局域网设备不会参与。'))
        );
      var links = actions.map(function (item) {
        return E('a', { class: 'btn', href: base + '/' + item[0] }, item[1]);
      });
      if (page === 'account' && next.reason === 'catalog_expired')
        links.push(
          E(
            'button',
            {
              class: 'btn',
              type: 'button',
              click: function () {
                return refreshDirectory();
              }
            },
            _('重新读取出口')
          )
        );
      if (next.reason === 'runtime_unavailable' && data.refreshRuntime)
        links.unshift(
          E(
            'button',
            { class: 'btn', type: 'button', click: retrySetupRuntime },
            _('重试读取 WARP 安装状态')
          )
        );
      if (next.stage === 'checks' && page === 'overview') {
        setupObserve.disabled = !!centerReads['exit-observe'];
        setupObserve.textContent = setupObserve.disabled
          ? _('正在检测地区…')
          : _('检测实际出口地区');
        links.unshift(setupObserve);
      }
      if (canShowPreparedTest) {
        setupPreparedTest.disabled = !canRunPreparedTest;
        setupPreparedTest.textContent = preparedPending
          ? _('正在检测路由器 WARP 出口…')
          : _('仅检测路由器 WARP 出口');
        links.unshift(setupPreparedTest);
      }
      children.push(E('div', { class: 'rp-actions' }, links));
      if (
        !statusMessage &&
        (next.stage === 'checks' || (page !== 'overview' && next.reason === 'off'))
      ) {
        setupSummary.textContent =
          _('首次设置') +
          ' · ' +
          _('第 %s 步').replace('%s', String(currentStep + 1)) +
          ' · ' +
          steps[currentStep];
        setupFold.replaceChildren.apply(setupFold, [setupSummary].concat(children.slice(1)));
        setupGuide.replaceChildren(setupFold);
      } else setupGuide.replaceChildren.apply(setupGuide, children);
    }
    function preparingToLogin() {
      return (
        !switchEnabled &&
        (switchPreparing ||
          (!switchPending &&
            feedback.fresh(wizardStatus, Date.now()) &&
            wizardStatus.state === 'preparing'))
      );
    }
    function powerLabel() {
      if (switchEnabled) return _('关闭 imOK');
      return preparingToLogin() ? _('结束登录准备') : _('开启 imOK');
    }
    var switchText = E(
      'p',
      {},
      _('新安装默认关闭。开关立即生效，无需点击页面底部保存；不会提交尚未保存的其他设置。')
    );
    var switchFeedback = E(
      'div',
      { hidden: true, class: 'imok-switch-feedback', role: 'status', 'aria-live': 'polite' },
      switchText
    );
    var powerButton = E(
      'button',
      {
        id: 'imok-power',
        class: 'btn cbi-button-action',
        click: function () {
          if (powerButton.disabled) return;
          switchFeedback.hidden = false;
          var action = switchEnabled || preparingToLogin() ? 'disable' : 'enable';
          if (action === 'enable' && setupRuntimePending && savedSetup.backend !== 'worker') {
            switchText.textContent = _('正在检查 WARP 安装状态。');
            return;
          }
          if (
            action === 'enable' &&
            savedSetup.backend !== 'worker' &&
            ['install', 'account', 'routing'].includes(setupStage)
          ) {
            switchText.textContent = setupHint;
            return;
          }
          powerButton.disabled = true;
          switchText.textContent = _('正在切换，等待后台确认…');
          command(action)
            .then(function (msg) {
              var result = JSON.parse(msg);
              if (!result || result.enabled !== (action === 'enable') || !result.nonce)
                throw Error(_('尚未收到切换确认，请查看实际运行状态。'));
              switchEnabled = result.enabled;
              switchPreparing = false;
              uci.set('routepilot', 'main', 'enabled', switchEnabled ? '1' : '0');
              uci.set('routepilot', 'main', 'preparing', '0');
              switchNonce = result.nonce;
              switchPending = { nonce: switchNonce, started: Date.now() };
              powerButton.textContent = powerLabel();
              updateFirstSetup();
            })
            .catch(function (e) {
              switchText.textContent = e.message;
              powerButton.disabled = false;
            });
        }
      },
      powerLabel()
    );
    updateFirstSetup();
    if (data.runtimeRead) data.runtimeRead.then(acceptSetupRuntime);
    var workers = pageWorkers.create({
      command,
      data,
      document,
      feedback,
      fs,
      helpDetails,
      notify,
      submitInput,
      uci,
      when,
      getStatus: function () {
        return wizardStatus;
      }
    });
    var connectionRows = E('div'),
      memoryRows = E('div'),
      connectionDirectory = E('div'),
      connectionHistory = E(
        'details',
        {
          class: 'rp-stat-details',
          id: 'imok-runtime-diagnostics',
          open: window.location.hash === '#imok-runtime-diagnostics' ? true : null
        },
        [
          E('summary', {}, _('连接记录与开关说明')),
          connectionRows,
          connectionDirectory,
          memoryRows,
          E('p', { class: 'rp-help' }, _('开关立即生效，无需保存；不会提交尚未保存的其他设置。'))
        ]
      );
    var protectionRows = E('div', {}, E('p', { class: 'rp-help' }, _('本次启动尚无断网保护事件')));
    var protectionHistory = E('details', { class: 'rp-stat-details', id: 'imok-guard-history' }, [
      E('summary', {}, _('断网保护记录')),
      protectionRows,
      E('p', { class: 'rp-help' }, _('保留本次启动最近 40 条状态变化，路由器重启后重新记录。'))
    ]);
    var historyKeys = {};
    var protectionStates = {
      blocking: _('已阻断外网'),
      ready: _('已恢复放行'),
      off: _('保护已关闭'),
      no_targets: _('没有受保护设备'),
      unverified: _('保护未确认')
    };
    var protectionReasons = {
      startup: _('等待出口和 DNS 就绪'),
      settings: _('接管范围已更新，等待出口和 DNS 就绪'),
      firewall_restored: _('防火墙保护规则已重建'),
      capture_stopped: _('分流接管已停止'),
      reconfigure: _('正在应用分流配置'),
      reconnect: _('线路正在重连或重新应用入口'),
      capture_unavailable: _('本地分流暂不可用，正在恢复'),
      dns_not_ready: _('尚未确认接管 DNS，设备保持阻断'),
      disabled: _('imOK 已关闭，断网保护已撤回'),
      verified: _('出口、转发和 DNS 已确认'),
      no_targets: _('请检查代理设备及其断网保护设置'),
      opt_out: _('断网保护已取消'),
      invalid_config: _('请检查保护范围和设备设置'),
      boot_hook: _('路由器的开机保护入口未启用'),
      flow_offload: _('检测到防火墙流量卸载'),
      firewall_error: _('无法确认防火墙规则')
    };
    function renderHistory(key, node, lines) {
      var next = JSON.stringify(lines);
      if (next === historyKeys[key]) return;
      node.replaceChildren(
        ...lines.map(function (line) {
          return E('p', { class: 'rp-help' }, [line]);
        })
      );
      historyKeys[key] = next;
    }
    function recoveryText(row, live) {
      if (!row || !row.retry) return '';
      var retry = row.retry;
      var reasons = {
        connect_failed: _('重连命令失败'),
        connect_timeout: _('重连命令超时'),
        connecting: _('客户端正在连接'),
        disconnected: _('客户端已断开'),
        disconnecting: _('客户端正在断开'),
        unavailable: _('客户端状态查询失败'),
        status_unknown: _('客户端返回的状态无法识别'),
        startup: _('WARP 启动失败'),
        config: _('配置检查失败'),
        apply: _('线路应用失败'),
        health: _('线路健康检查失败'),
        memory_recovery: _('持续内存压力触发 WARP 恢复'),
        recovery_expired: _('原客户端恢复超时，重建专用线路'),
        scheduled_rebuild: _('每日定时重建 WARP 客户端'),
        client_exited: _('WARP 进程已退出')
      };
      var parts = [
        Object.prototype.hasOwnProperty.call(reasons, retry.reason) && reasons[retry.reason]
      ];
      if (Number.isSafeInteger(retry.attempts) && retry.attempts >= 0) {
        if (retry.action !== 'restart') parts.push(_('重连 %s 次').replace('%s', retry.attempts));
        else if (!row.cause) parts.push(_('连续失败 %s 次').replace('%s', retry.attempts));
      }
      if (row.control_path === 'repaired') parts.push(_('已修复 WARP 出网规则'));
      if (row.control_path === 'failed') parts.push(_('WARP 出网规则检查失败'));
      if (live && Number.isFinite(retry.seconds) && retry.seconds >= 0) {
        var elapsed = Math.max(0, Math.floor(Date.now() / 1000 - row.time));
        var seconds = Math.max(0, retry.seconds - elapsed);
        var actions = {
          connect: _('%s 秒后重试'),
          restart: _('%s 秒后重试'),
          rebuild: _('%s 秒后重建客户端'),
          withdraw: _('%s 秒后仍未恢复将撤回接管')
        };
        if (Object.prototype.hasOwnProperty.call(actions, retry.action))
          parts.push(
            seconds ? actions[retry.action].replace('%s', seconds) : _('正在等待下一次检查')
          );
      }
      return parts.filter(Boolean).join(' · ');
    }
    function updateConnectionHistory(data, status) {
      var causes = {
        memory_recovery: _('持续内存压力触发 WARP 恢复'),
        recovery_expired: _('原客户端恢复超时，重建专用线路'),
        scheduled_rebuild: _('每日定时重建 WARP 客户端'),
        client_exited: _('WARP 进程已退出'),
        status_unknown: _('客户端返回的状态无法识别')
      };
      var observed = {
        connecting: _('客户端正在连接'),
        disconnected: _('客户端已断开'),
        disconnecting: _('客户端正在断开'),
        unavailable: _('客户端状态查询失败')
      };
      function memoryLine(sample) {
        if (!sample || !Number.isFinite(sample.anon_kib) || !Number.isFinite(sample.available_kib))
          return '';
        return _('WARP 匿名内存 %s MiB，整机可用 %s MiB')
          .replace('%s', Math.round(sample.anon_kib / 1024))
          .replace('%s', Math.round(sample.available_kib / 1024));
      }
      var rows =
        data && Array.isArray(data.events)
          ? data.events
              .filter(function (row) {
                return row && typeof row === 'object';
              })
              .slice(-6)
              .reverse()
          : [];
      var lines = rows.map(function (row) {
        var label = row.recovering
          ? _('短暂中断，等待原客户端恢复')
          : row.state === 'running'
            ? _('连接已恢复 / 已运行')
            : row.state === 'error'
              ? _('连接异常')
              : row.state === 'disabled'
                ? _('已关闭')
                : row.state === 'waiting_devices'
                  ? _('等待设备 DHCP 租约')
                  : _('状态变化');
        return (
          when(row.time) +
          ' · ' +
          [
            label,
            recoveryText(row, false) || causes[row.cause],
            !row.retry && observed[row.initial_status],
            memoryLine(row.warp_memory)
          ]
            .filter(Boolean)
            .join(' · ') +
          (row.fallback === 'blocked'
            ? _(' · 断网保护已阻断外网')
            : row.fallback === 'direct'
              ? _(' · 已撤回接管，保持直连')
              : row.fallback === 'unknown'
                ? _(' · 网络路径未确认')
                : '')
        );
      });
      if (!lines.length) lines.push(_('尚无连接变化记录'));
      renderHistory('connection', connectionRows, lines);
      var samples = (data && Array.isArray(data.memory) ? data.memory : []).slice(-3);
      var recent = status && status.warp_memory;
      if (
        recent &&
        !samples.some(function (s) {
          return s && s.pid === recent.pid && s.sampled_at === recent.sampled_at;
        })
      )
        samples.push(recent);
      renderHistory(
        'memory',
        memoryRows,
        samples.reverse().flatMap(function (sample) {
          var label = memoryLine(sample);
          return label ? [when(sample.sampled_at) + ' · ' + label] : [];
        })
      );
      if (page !== 'overview') return;
      var records = data && Array.isArray(data.protection) ? data.protection : [];
      var protectionLines = records
        .slice(-40)
        .reverse()
        .flatMap(function (row) {
          if (
            !row ||
            !Number.isFinite(row.time) ||
            row.time <= 0 ||
            !Object.prototype.hasOwnProperty.call(protectionStates, row.state)
          )
            return [];
          var scope =
            row.scope === 'lan' ? _('所选局域网') : row.scope === 'devices' ? _('所选设备') : '';
          var reason = Object.prototype.hasOwnProperty.call(protectionReasons, row.reason)
            ? protectionReasons[row.reason]
            : '';
          return [
            [when(row.time), protectionStates[row.state], scope, reason].filter(Boolean).join(' · ')
          ];
        });
      if (!protectionLines.length) protectionLines.push(_('本次启动尚无断网保护事件'));
      renderHistory('protection', protectionRows, protectionLines);
    }
    var overview = pageOverview.create({
      base,
      buildInfo,
      bytes,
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
      getCatalog: function () {
        return catalog;
      },
      enabled: function () {
        return switchEnabled;
      },
      preparingToLogin
    });
    if (page === 'overview') overview.nodes.appendChild(directoryStatus);
    var dashboard =
      page === 'overview' && context.embedded
        ? context.embedded.dashboard({
            overview,
            feedback,
            bytes,
            base,
            ui,
            usage: pageDevices.renderUsage({
              bytes,
              fs,
              helpDetails,
              isCurrentView,
              panel,
              compact: true,
              base
            }),
            connectionRows,
            testButton,
            powerButton,
            enabled: function () {
              return switchEnabled;
            },
            preparing: preparingToLogin
          })
        : null;
    var rules = pageRules.create({
      base,
      command,
      isCurrentView,
      page,
      panel,
      ruleDataPage,
      ruleSection,
      ruleSectionNames,
      ruleSections,
      rulesCounts,
      rulesProgress,
      rulesTime,
      self,
      showImokModal,
      sourcePickers,
      submitInput,
      ui,
      when
    });
    var testCard = E('div', { class: 'imok-panel imok-web-tests' }, [
      E('h3', {}, _('网站连通性检测')),
      testsInfo,
      testButton,
      E(
        'table',
        { class: 'table' },
        [
          E('tr', { class: 'tr table-titles' }, [
            E('th', {}, _('网站')),
            E('th', {}, _('检测线路')),
            E('th', {}, _('结果')),
            E('th', {}, _('HTTPS 耗时'))
          ])
        ].concat(testRows)
      ),
      E(
        'p',
        { class: 'rp-help' },
        _('检测 HTTPS 能否建立连接；耗时不是 Ping，也不代表视频速度或网站登录一定可用。')
      )
    ]);
    var receiveState = E('p', { role: 'status', 'aria-live': 'polite' }, _('正在读取接收观测…')),
      receiveCounts = E('p'),
      receiveCoverage = E('p');
    var receiveCard = E('div', { class: 'cbi-section' }, [
      E('h3', {}, _('WARP 客户端 UDP 接收观测')),
      receiveState,
      receiveCounts,
      receiveCoverage,
      helpDetails(
        _(
          '约每 100 毫秒采样，每秒更新。队列表示内核接收内存，峰值取最近约 60 秒。新增丢弃从各连接建立观测基线后累计，包含已识别隧道和其他公网 UDP。'
        )
      )
    ]);
    function updateReceive(data, status) {
      if (status && status.backend === 'worker') {
        receiveState.textContent = _('当前使用 TCP 备用线路；此处的 WARP UDP 观测不适用。');
        receiveCounts.textContent = '';
        receiveCoverage.textContent = '';
        return;
      }
      var state = feedback.receiveState(data, status, Date.now()),
        names = {
          unavailable: _('接收观测不可用，不能确认队列或丢包情况。'),
          stale: _('接收观测已过期或连接已改变，旧数据不能代表当前网络。'),
          inactive: _('当前没有运行中的隧道观测。'),
          no_sockets: _('暂未观测到客户端公网 UDP 连接，不能据此认定没有丢包。'),
          observing: _('正在进行只读接收观测。'),
          partial: _('正在观测，但存在漏采或计数重置，数据不完整。')
        };
      receiveState.textContent = names[state];
      receiveCounts.textContent = '';
      receiveCoverage.textContent = '';
      if (state !== 'observing' && state !== 'partial') return;
      receiveCounts.textContent =
        _('当前接收积压：') +
        (data.queue_now / 1048576).toFixed(2) +
        ' MiB · ' +
        _('最近采样峰值：') +
        (data.peak_queue / 1048576).toFixed(2) +
        ' MiB · ' +
        _('本次观测新增丢弃：') +
        data.observed_drops;
      receiveCoverage.textContent =
        _('连接数：') +
        data.socket_count +
        ' · ' +
        _('已识别隧道：') +
        data.known_ingress_count +
        ' · ' +
        _('其他公网 UDP：') +
        data.other_public_udp_count +
        ' · ' +
        _('观测开始：') +
        when(data.started_at) +
        ' · ' +
        _('最近更新：') +
        when(data.time);
    }
    var pendingApply = null,
      pendingUpdate = null;
    function showCounts(parent, counts) {
      parent.replaceChildren();
      var names = {
        china: _('中国 IP'),
        china_domains: _('中国域名'),
        gfw: _('代理域名'),
        whitelist: _('直连域名')
      };
      Object.keys(names).forEach(function (k) {
        parent.appendChild(
          E(
            'span',
            { style: 'display:inline-block;margin-right:18px' },
            names[k] +
              '：' +
              (counts && counts[k] != null ? Number(counts[k]).toLocaleString() : '—')
          )
        );
      });
    }
    function updateFeedback(v) {
      if (v.state === 'running' && !feedback.updateRunning(v, Date.now()))
        v = Object.assign({}, v, {
          state: 'unknown',
          phase: _('更新状态已过期，结果未知；可重新更新')
        });
      lastRule = v;
      rulesProgress.textContent =
        (v.state === 'running' ? _('更新中 · ') + String(v.percent || 0) + '% · ' : '') +
        String(v.phase || _('尚未更新')) +
        (v.state === 'blocked' ? ' · ' + _('候选尚未应用，等待确认') : '');
      rulesProgress.style.color =
        v.state === 'failed'
          ? 'var(--imok-danger)'
          : v.state === 'success'
            ? 'var(--imok-success)'
            : 'var(--imok-accent)';
      rulesTime.textContent = _('最后成功更新：') + when(v.last_success_at);
      showCounts(rulesCounts, v.counts);
      if (pendingUpdate && v.request_id === pendingUpdate.nonce) {
        pendingUpdate.started = Date.now();
        pendingUpdate.timedOut = false;
        pendingUpdate.box.replaceChildren(
          E('p', {}, rulesProgress.textContent),
          E('p', {}, rulesTime.textContent)
        );
        var counts = E('div');
        showCounts(counts, v.counts);
        pendingUpdate.box.appendChild(counts);
        if (['success', 'failed', 'blocked', 'unknown'].indexOf(v.state) >= 0) pendingUpdate = null;
      }
    }
    function checkUpdateReceipt() {
      var request = pendingUpdate;
      if (!request || request.timedOut || Date.now() - request.started < 45000) return;
      request.timedOut = true;
      request.box.replaceChildren(
        E('p', { role: 'status' }, _('尚未确认后台是否接收本次更新。可重新读取状态或关闭窗口。')),
        E(
          'button',
          {
            class: 'btn',
            click: function () {
              if (!isCurrentView() || pendingUpdate !== request) return;
              return readRuntimeFiles();
            }
          },
          _('重新读取实际状态')
        )
      );
    }
    function submitSettings(update) {
      if (saveInFlight) return saveInFlight;
      if (
        update &&
        uci.get('routepilot', 'main', 'enabled') !== '1' &&
        uci.get('routepilot', 'main', 'preparing') !== '1'
      ) {
        notify(_('规则更新需要主线路已开启或登录环境已就绪；当前仅可浏览已有规则。'), true);
        return Promise.resolve(false);
      }
      if (update && feedback.updateRunning(lastRule, Date.now())) {
        var b = E('div', {}, lastRule.phase);
        pendingUpdate = { nonce: lastRule.request_id, box: b, started: Date.now() };
        showImokModal(_('规则正在更新'), [
          b,
          E('button', { class: 'btn', click: ui.hideModal }, _('关闭'))
        ]);
        return Promise.resolve();
      }
      var nonce = requestID(),
        box = E('div', {}, E('p', {}, _('正在检查本插件配置…')));
      function setNonce() {
        uci.set('routepilot', 'main', update ? 'update_nonce' : 'apply_nonce', nonce);
      }

      showImokModal(update ? _('规则更新进度') : _('应用配置'), [
        box,
        E(
          'button',
          {
            class: 'btn',
            click: function () {
              ui.hideModal();
            }
          },
          _('关闭')
        )
      ]);
      const guarded = atomicSave || buildInfo.package?.startsWith('5.2.');
      const token = nonce + ':' + (data[0] || '0');
      let reserved = false;
      async function gate(action) {
        if (!guarded) return;
        const result = JSON.parse(await command(action, token));
        if (result.request_id !== nonce) throw Error(_('配置已变化，请刷新后再保存'));
      }
      // Local parsing and user confirmation must not hold a router reservation.
      let next, guardAck;
      const parse = () => (update ? setNonce() : m.save(setNonce, true));
      saveInFlight = Promise.resolve()
        .then(() => {
          if (atomicSave) return parse();
        })
        .then(() => {
          if (atomicSave) {
            next = formSnapshot();
            guardAck = update ? [] : confirmGuardLoss(next);
          }
          return gate('settings-begin');
        })
        .then(function () {
          reserved = guarded;
          if (!atomicSave) return parse();
        })
        .then(function () {
          if (!atomicSave) return uci.save();
        })
        .then(() => gate(atomicSave ? 'settings-prepare' : 'settings-commit-check'))
        .then(function () {
          if (!atomicSave) return commitConfig('routepilot');
          return submitInput('settings-input', 'settings-write', {
            epoch: data[0] || '0',
            owner: nonce,
            update: !!update,
            guard_ack: guardAck,
            edits: update ? {} : formChanges(next)
          })
            .catch(async (error) => {
              let proof;
              try {
                proof = JSON.parse(
                  await command('settings-result', nonce + (update ? ':update' : ':apply'))
                );
              } catch (_) {
                throw error;
              }
              if (!proof.saved || proof.request_id !== nonce) throw error;
              return proof;
            })
            .then((result) => {
              if (!result.saved || result.nonce !== nonce)
                throw Error(_('配置已变化，请刷新后再保存'));
              if (!update) baseRows = next;
            });
        })
        .finally(async () => {
          if (reserved) await gate('settings-finish').catch(() => {});
        })
        .then(function () {
          if (update) pendingUpdate = { nonce: nonce, box: box, started: Date.now() };
          else pendingApply = { nonce: nonce, box: box, started: Date.now() };
          committedOrganization = uci.get('routepilot', 'main', 'organization') || '';
          savedSetup = wizardConfig();
          updateFirstSetup();
          delete wizardActions.org;
          updateWizard();
          if (!update && ruleSection === 'sources') {
            Object.keys(sourcePickers).forEach(function (kind) {
              var picker = sourcePickers[kind];
              picker.savedUrl = String(uci.get('routepilot', 'main', kind + '_url') || '');
              picker.saved.textContent = _('当前已保存地址：') + (picker.savedUrl || _('未设置'));
              picker.describe(picker.savedUrl);
            });
            rules.reload();
          }
          box.textContent = update
            ? _('请求已提交，等待后台开始更新…')
            : _('配置已提交，正在等待实际应用结果…');
          if (!update && page === 'dns') {
            dns.clearDraft();
            if (dnsDraft) dnsDraft.committed();
          }
          return { nonce: nonce };
        })
        .catch(function (e) {
          var reason = String(e.message || '');
          if (/uci\/commit failed with error -32002\b/.test(reason))
            reason = _('当前 LuCI 会话没有提交 imOK 配置的权限。请退出并重新登录 LuCI 后重试。');
          else if (/uci\/commit failed with ubus code 6\b/.test(reason))
            reason = _(
              '路由器拒绝提交 imOK 配置。请确认 LuCI 有写权限，并等待其他配置应用完成后重试。'
            );
          box.textContent = [
            update ? _('规则更新请求未确认。') : _('配置提交未确认。'),
            reason,
            _('请核对当前状态，再重试。')
          ].join(' ');
          if (center && wizardActions.org) failWizardStep('org');
          return false;
        })
        .finally(function () {
          saveInFlight = null;
        });
      return saveInFlight;
    }
    self.applySettings = function () {
      return submitSettings(false);
    };
    self.requestRulesUpdate = function () {
      return submitSettings(true);
    };
    var runtimeFiles = [
      'status.json',
      'update.json',
      'connectivity.json',
      'receive.json',
      'dns-state.json',
      'dns-tests.json',
      'backup-node.json',
      'backup-test.json',
      'cloud-state.json',
      'backup-scan.json',
      'relay-tests.json',
      'relay-observed.json',
      'warp-state.json',
      'exit-observation.json',
      'traffic.json',
      'connection-events.json',
      'cloud-directory-state.json',
      'warp-dns-tests.json',
      'speed-tests.json',
      'lan-dns-domestic.json',
      'lan-dns-foreign.json',
      'speed-compare.json',
      'endpoint-quality.json',
      'prepared-exit-test.json'
    ];
    var runtimeSlots =
      {
        overview: [0, 2, 3, 14, 15, 18],
        account: [0, 12, 13, 21],
        endpoint: [0, 13, 22],
        routing: [0, 2, 13, 21],
        devices: [0],
        dns: [0, 4, 5, 17, 19, 20],
        workers: [0, 6, 7, 8, 9, 10, 11, 13, 15, 16],
        'rules-overview': [0, 1],
        'rules-sources': [0],
        'rules-manage': [0],
        'rules-custom': [0],
        backup: []
      }[page] || [];
    function applyRuntimeFiles(files) {
      if (!isCurrentView()) return;
      if (!feedback.diagnosticValid(files[2])) files[2] = null;
      if (!feedback.dnsTestValid(files[5])) files[5] = null;
      var hasDirectory = page === 'workers';
      if (files[15]) updateConnectionHistory(files[15], files[0]);
      if (hasDirectory) workers.updateDirectory(files[16]);
      wizardStatus = files[0];
      wizardTest = files[2];
      if (self.refreshPanels) Promise.resolve().then(self.refreshPanels);
      startInitialAccountRead();
      if (page === 'overview') updatePreparedExit(files[23]);
      if (
        (page === 'account' || page === 'routing') &&
        files[21] &&
        files[21].id &&
        Array.isArray(files[21].targets)
      )
        comparisonResult = files[21];
      if (page === 'workers') {
        workers.update(files[6], files[7], files[0], files[8], files[9], files[10], files[11]);
      }
      if (page === 'endpoint') endpoint.updateQuality(files[0], files[22]);
      if (page === 'dns') {
        dns.update(files[0], files[4], files[5], files[17], files[19], files[20]);
      }
      if (center || page === 'overview') {
        warpState = files[12] || warpState;
        exitObservation = files[13] || exitObservation;
        if (center) updateCenter();
      }
      if (page === 'overview') {
        powerButton.textContent = powerLabel();
        overview.update(
          files[0],
          files[2],
          preparedRuntimeMessage(files[0]),
          recoveryText(files[0], true)
        );
        overview.updateTraffic(files[14]);
        updateReceive(files[3], files[0]);
        speed.update(files[0], files[18]);
        if (dashboard) dashboard(files);
      }
      if (page === 'devices' && deviceLeaseHint) {
        var deviceStatus = files[0],
          currentDeviceStatus = feedback.fresh(deviceStatus, Date.now());
        var leaseMessage = currentDeviceStatus
          ? deviceStatus.device_wait_message ||
            (deviceStatus.state === 'waiting_devices' ? deviceStatus.message : '')
          : '';
        var summary = feedback.overviewSummary(
          { enabled: switchEnabled, nonce: wizardConfig().nonce },
          deviceStatus,
          null,
          Date.now()
        );
        var warning = {
          ipv6: _('IPv6 代理未就绪，IPv6 保持保护性阻断'),
          ipv6_unknown: _('IPv6 保护状态未确认'),
          apply: _('新设备策略待应用'),
          stopping: _('关闭接管待确认'),
          stop_failed: _('关闭未完成'),
          stale: _('运行状态未知')
        };
        leaseMessage = [warning[summary.reason], leaseMessage].filter(Boolean).join(' · ');
        deviceLeaseHint.textContent = leaseMessage;
        deviceLeaseHint.hidden = !leaseMessage;
      }
      if (page === 'workers') {
        workers.updateProgress();
      }
      if (hasDirectory) workers.refreshDirectoryIfNeeded();
      var v = files[0],
        fresh = feedback.fresh(v, Date.now());
      if (switchPending) {
        var confirmation;
        if (
          fresh &&
          !v.recovering &&
          v.applied_nonce === switchPending.nonce &&
          (v.state === (switchEnabled ? 'running' : 'disabled') ||
            (switchEnabled && v.state === 'waiting_devices'))
        ) {
          confirmation =
            v.state === 'waiting_devices'
              ? v.message || _('等待核对设备地址')
              : switchEnabled
                ? _('已开启，正在按保存的范围和规则接管网络。')
                : _('已关闭，本插件已退出接管；恢复此前的网络方式。');
        } else if (
          fresh &&
          !v.recovering &&
          v.state === 'error' &&
          v.attempted_nonce === switchPending.nonce
        ) {
          confirmation = (switchEnabled ? _('开启失败：') : _('关闭失败：')) + v.message;
        } else if (Date.now() - switchPending.started > 45000) {
          switchText.textContent = _('尚未收到切换确认，正在重新读取运行状态。');
          powerButton.disabled = false;
          if (Date.now() - switchPending.started > 120000) confirmation = switchText.textContent;
        }
        if (confirmation) {
          switchText.textContent = confirmation;
          powerButton.disabled = false;
          switchPending = null;
        }
      }
      updateFirstSetup();
      if (v) {
        var exitName =
            v.backend === 'worker'
              ? v.backup_name || _('Workers 备用')
              : directoryLabel(v.exit, catalog),
          message = preparedRuntimeMessage(v) || v.message || v.state;
        status.textContent =
          [message, recoveryText(v, true)].filter(Boolean).join(' · ') +
          ' · ' +
          _('出口：') +
          exitName +
          ' · IP ' +
          String(v.exit_ip || '—') +
          (v.state === 'running' && v.scope === 'lan'
            ? ' · ' + _('所选局域网')
            : v.state === 'running' && v.scope === 'devices' && Array.isArray(v.devices)
              ? ' · ' + _('接管设备：') + v.devices.length
              : '');
        status.style.color =
          fresh && v.state === 'running' && !v.recovering
            ? 'var(--imok-success)'
            : v.state === 'error'
              ? 'var(--imok-danger)'
              : 'var(--imok-text-secondary)';
        if (!fresh) {
          status.textContent = _('运行状态已过期，无法确认 WARP 或直连是否生效；请检查服务。');
          status.style.color = 'var(--imok-warning)';
        }
        if (pendingApply) {
          var p = pendingApply;
          if (fresh && v.rejected_nonce === p.nonce) {
            p.box.textContent = _('应用失败：') + v.message;
            pendingApply = null;
          } else if (
            fresh &&
            v.applied_nonce === p.nonce &&
            ['running', 'disabled', 'preparing', 'waiting_devices'].indexOf(v.state) >= 0
          ) {
            var applied = feedback.overviewSummary(
              { enabled: switchEnabled, nonce: p.nonce },
              v,
              null,
              Date.now()
            );
            var detail = {
              ipv6: _('IPv6 代理未就绪，IPv6 保持保护性阻断'),
              ipv6_unknown: _('IPv6 保护状态未确认'),
              pending_devices: _('部分设备待核对地址'),
              guard: _('受保护设备等待放行'),
              tunnel: _('线路等待恢复'),
              unknown_tunnel: _('客户端连接状态待确认')
            }[applied.reason];
            p.box.textContent =
              v.state === 'waiting_devices'
                ? v.message
                : detail
                  ? _('后台已应用本次配置') + ' · ' + detail
                  : _('已应用成功：') + status.textContent;
            if (!detail && ['routing', 'devices'].includes(page) && setupStage === 'power')
              p.box.replaceChildren(
                E('p', {}, setupHint),
                E('a', { class: 'btn', href: base + '/overview#imok-power' }, _('前往总览'))
              );
            else if (!detail && page === 'routing' && setupReason === 'devices')
              p.box.replaceChildren(
                E(
                  'p',
                  {},
                  _(
                    '出口与按设备接管已保存。请先到「设备与分流 → 设备策略」启用至少一台需要代理的设备。'
                  )
                ),
                E('a', { class: 'btn', href: base + '/cloudflare/devices' }, _('前往设备'))
              );
            pendingApply = null;
          } else if (
            fresh &&
            !v.recovering &&
            v.state === 'error' &&
            v.attempted_nonce === p.nonce
          ) {
            p.box.textContent = _('应用失败：') + v.message;
            pendingApply = null;
          }
        }
      } else status.textContent = _('尚无运行状态，未能确认服务是否生效。');
      if (pendingApply && Date.now() - pendingApply.started > 45000) {
        var unknown = pendingApply;
        pendingApply = null;
        unknown.box.replaceChildren(
          E('p', {}, _('配置已提交，实际应用结果未知。')),
          E(
            'button',
            {
              class: 'btn',
              click: function () {
                if (!isCurrentView() || pendingApply) return;
                if (uci.get('routepilot', 'main', 'apply_nonce') !== unknown.nonce) {
                  unknown.box.textContent = _('已有较新的配置提交，请核对新版本的应用结果。');
                  return;
                }
                unknown.started = Date.now();
                pendingApply = unknown;
                unknown.box.textContent = _('正在重新读取运行状态…');
                return readRuntimeFiles();
              }
            },
            _('重新读取实际状态')
          )
        );
      }
      if (ruleSection === 'overview' && files[1]) updateFeedback(files[1]);
      else
        rulesProgress.textContent = _(
          '尚无更新记录；点击“规则与更新 → 立即更新规则”查看完整反馈。'
        );
      checkUpdateReceipt();
      var t = files[2];
      if (t) {
        var detecting = feedback.diagnosticRunning(t, Date.now()),
          staleTest =
            feedback.diagnosticStale(t, v, Date.now()) ||
            (center &&
              v &&
              (v.applied_nonce !== wizardConfig().nonce ||
                (v.backend !== 'worker' && v.exit !== configuredExit())));
        testButton.disabled =
          detecting ||
          (center && (!feedback.fresh(v, Date.now()) || v.recovering || v.state !== 'running'));
        testsInfo.textContent = detecting
          ? _('正在检测，最长约 20 秒…')
          : (t.state === 'running'
              ? _('检测已中断或超时，结果未知；可以重新检测。')
              : (t.automatic ? _('后台检测时间：') : _('检测时间：')) + when(t.finished_at)) +
            ' · ' +
            _('代理出口：') +
            String(t.exit_ip || '—') +
            (staleTest ? ' · ' + _('历史结果已过期，不能代表当前网络，请重新检测') : '');
        (t.results || []).forEach(function (r) {
          var c = testCells[r.id];
          if (!c) return;
          c.result.textContent = (staleTest ? _('历史：') : '') + (r.message || _('等待检测'));
          c.result.style.color = staleTest
            ? 'var(--imok-text-muted)'
            : r.state === 'ok'
              ? 'var(--imok-success)'
              : r.state === 'pending'
                ? 'var(--imok-accent)'
                : r.state === 'restricted'
                  ? 'var(--imok-warning)'
                  : 'var(--imok-danger)';
          c.delay.textContent = r.ms != null ? r.ms + ' ms' : '—';
        });
      } else {
        testButton.disabled = !!(
          center &&
          (!feedback.fresh(v, Date.now()) || v.recovering || v.state !== 'running')
        );
        testsInfo.textContent = _('暂未取得有效的网站检测结果，请重新检测。');
        Object.keys(testCells).forEach(function (k) {
          testCells[k].result.textContent = _('未检测');
          testCells[k].result.style.color = '';
          testCells[k].delay.textContent = '—';
        });
      }
      if (page === 'account' || page === 'routing') {
        refreshComparison();
      }
      if (page === 'endpoint') return endpoint.poll();
      if (ruleDataPage) return rules.read(false);
    }
    var snapshotSequence = 0;
    function readRuntimeFiles() {
      var sequence = ++snapshotSequence;
      var slots = runtimeSlots;
      if (
        page === 'overview' &&
        ((!preparedSnapshotRead && preparingToLogin() && savedSetup.exit_id) ||
          (preparedExit && preparedExit.pending && preparedExit.id))
      ) {
        preparedSnapshotRead = true;
        slots = slots.concat(23);
      }
      return pageShared.readRuntimeFiles(
        runtimeFiles,
        slots,
        function (files) {
          if (sequence === snapshotSequence && isCurrentView()) return applyRuntimeFiles(files);
        },
        fs
      );
    }
    var initialOverviewAt = 0,
      initialOverviewRead =
        data.initialOverviewRead &&
        data.initialOverviewRead.then(function (files) {
          if (!isCurrentView()) return;
          if (feedback.fresh(files[0], Date.now())) initialOverviewAt = Date.now();
          return applyRuntimeFiles(files);
        });
    if (activeWorkspacePoll && typeof poll.remove === 'function') poll.remove(activeWorkspacePoll);
    var workspacePoll = (activeWorkspacePoll = function () {
      if (!isCurrentView()) {
        if (typeof poll.remove === 'function') poll.remove(workspacePoll);
        return Promise.resolve();
      }
      if (initialOverviewRead) {
        var first = initialOverviewRead;
        initialOverviewRead = null;
        return first.then(function () {
          if (!isCurrentView() || Date.now() - initialOverviewAt < 2000) return;
          return readRuntimeFiles();
        });
      }
      return readRuntimeFiles();
    });
    poll.add(workspacePoll, 2);
    function requestChecksum(text) {
      var bytes = new TextEncoder().encode(text),
        size = (bytes.length + 72) & ~63,
        padded = new Uint8Array(size);
      padded.set(bytes);
      padded[bytes.length] = 128;
      new DataView(padded.buffer).setUint32(size - 4, bytes.length * 8);
      var h = [
          0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
          0x5be0cd19
        ],
        k = [
          0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
          0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
          0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
          0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
          0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
          0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
          0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
          0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
          0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
          0xc67178f2
        ];
      function r(x, n) {
        return (x >>> n) | (x << (32 - n));
      }
      var words = new Int32Array(64),
        view = new DataView(padded.buffer);
      for (var off = 0; off < size; off += 64) {
        for (var i = 0; i < 16; i++) words[i] = view.getInt32(off + i * 4);
        for (i = 16; i < 64; i++) {
          var x = words[i - 15],
            y = words[i - 2];
          words[i] =
            (words[i - 16] +
              (r(x, 7) ^ r(x, 18) ^ (x >>> 3)) +
              words[i - 7] +
              (r(y, 17) ^ r(y, 19) ^ (y >>> 10))) |
            0;
        }
        var a = h[0],
          b = h[1],
          c = h[2],
          d = h[3],
          e = h[4],
          f = h[5],
          g = h[6],
          v = h[7];
        for (i = 0; i < 64; i++) {
          var t =
              (v + (r(e, 6) ^ r(e, 11) ^ r(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + words[i]) | 0,
            u = ((r(a, 2) ^ r(a, 13) ^ r(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
          v = g;
          g = f;
          f = e;
          e = (d + t) | 0;
          d = c;
          c = b;
          b = a;
          a = (t + u) | 0;
        }
        [a, b, c, d, e, f, g, v].forEach(function (value, n) {
          h[n] = (h[n] + value) | 0;
        });
      }
      return h
        .map(function (value) {
          return (value >>> 0).toString(16).padStart(8, '0');
        })
        .join('');
    }
    function requestID() {
      if (!window.crypto || !window.crypto.getRandomValues)
        throw Error(_('浏览器不支持安全请求标识，请更新浏览器后重试'));
      var words = new Uint32Array(4);
      window.crypto.getRandomValues(words);
      return Array.prototype.map
        .call(words, function (v) {
          return v.toString(16).padStart(8, '0');
        })
        .join('');
    }
    function boundRequest(payload) {
      var id = requestID(),
        text = JSON.stringify({ request_id: id, payload: payload });
      return { id: id, text: text, token: id + ':' + requestChecksum(text) };
    }
    var backupCard = pageBackup.render(panel, command, notify, boundRequest, fs, uci);

    function saveOrganizationOnly() {
      var org = organizationOption.formvalue('main');
      if (org == null) org = uci.get('routepilot', 'main', 'organization') || '';
      return submitInput('organization-input', 'warp-org-save', {
        organization: String(org).trim()
      }).then(function (result) {
        uci.set('routepilot', 'main', 'organization', result.organization);
        uci.set('routepilot', 'main', 'apply_nonce', result.nonce);
        committedOrganization = result.organization;
        delete wizardActions.org;
        updateWizard();
        return result;
      });
    }
    function countryName(code) {
      return (
        {
          US: '美国',
          KR: '韩国',
          JP: '日本',
          SG: '新加坡',
          HK: '香港',
          TW: '台湾',
          DE: '德国',
          GB: '英国',
          CN: '中国',
          AU: '澳大利亚',
          CA: '加拿大'
        }[code] ||
        code ||
        _('未知')
      );
    }
    var centerState = E('div', { role: 'status', 'aria-live': 'polite' }),
      centerCountry = E('span', { class: 'rp-summary-tag', role: 'status', 'aria-live': 'polite' }),
      centerObservationHelp = E('span', {
        class: 'rp-help',
        id: 'imok-exit-check-help',
        role: 'status'
      }),
      centerWarpAuth = E('span', { class: 'rp-summary-tag' }),
      centerAPIAuth = E('span', { class: 'rp-summary-tag' }),
      centerAuth = E('div', { class: 'rp-auth-badges' }, [
        centerWarpAuth,
        centerAPIAuth,
        centerCountry
      ]),
      warpInfo = E('p', { role: 'status', 'aria-live': 'polite' });
    function observationCurrent(row, st) {
      return (
        row &&
        st &&
        row.state === 'done' &&
        typeof row.ip === 'string' &&
        !!row.ip &&
        /^[A-Z]{2}$/.test(row.country) &&
        feedback.fresh(st, Date.now()) &&
        st.state === 'running' &&
        [
          'runtime_id',
          'generation',
          'applied_nonce',
          'exit',
          'backend',
          'endpoint_generation'
        ].every(function (k) {
          return row[k] === st[k];
        }) &&
        Date.now() / 1000 - row.time >= -5 &&
        Date.now() / 1000 - row.time <= 300
      );
    }
    function preparedRuntimeMessage(state) {
      if (
        state?.state !== 'preparing' ||
        state.message !== '登录环境已就绪；请完成邮箱登录，再自动读取出口'
      )
        return '';
      if (catalog.available)
        return (
          _('登录环境已就绪，分流尚未开启；已读到 ') +
          catalog.networks.length +
          _(' 个账户网络（未验证连通性）')
        );
      if (directoryPending) return _('正在检查账户。');
      if (registeredHere || catalog.last_success_at || setupRuntime?.registration_files_present)
        return _('登录环境已就绪；出口目录暂未取得，可重新检查账户，或到分流设置刷新目录');
      if (setupRuntime?.registration_files_present === false)
        return _('登录环境已就绪。请完成邮箱验证和路由器注册，成功后会自动读取账户出口。');
      return _('登录环境已就绪');
    }
    function updateCenter() {
      var st = wizardStatus,
        fresh = feedback.fresh(st, Date.now()),
        running = fresh && st && st.state === 'running';
      var saved = wizardConfig();
      var lineSummary = feedback.overviewSummary(
        { enabled: uci.get('routepilot', 'main', 'enabled') === '1', nonce: saved.nonce },
        st,
        null,
        Date.now()
      );
      var lineLabels = {
        preparing: _('已保存，登录准备中'),
        disabled: _('已保存，待开启'),
        starting: _('开启待确认'),
        stopping: _('关闭待确认'),
        stop_failed: _('关闭失败'),
        apply: _('旧配置运行中，新配置待应用'),
        ipv6: _('部分生效 · IPv6 保护性阻断'),
        ipv6_unknown: _('IPv6 保护待确认'),
        pending_devices: _('部分设备待核对地址'),
        guard: _('设备保护待放行')
      };
      centerState.textContent = running
        ? (st.backend === 'worker' ? _('当前使用 Workers 备用') : _('当前使用 WARP 主线路')) +
          ' · ' +
          _('实际协议：') +
          (st.protocol || _('尚未确认')) +
          (st.protocol_warning ? _('（上次确认）') : '') +
          ' · ' +
          _('出口：') +
          (st.backend === 'worker'
            ? st.backup_name || _('Workers 备用')
            : catalog.available
              ? directoryLabel(st.exit, catalog)
              : String(st.exit || _('待确认'))) +
          ' · IP ' +
          (st.exit_ip || '—')
        : !fresh
          ? _('○ 状态过期，当前连接未确认')
          : st && st.state === 'disabled'
            ? _('○ 已关闭')
            : preparedRuntimeMessage(st) || (st && st.message) || _('○ 尚无运行状态');
      var attention =
        ['partial', 'unavailable'].includes(lineSummary.state) ||
        ['stopping', 'starting', 'stale'].includes(lineSummary.reason);
      if (attention && lineLabels[lineSummary.reason]) {
        var observed = running ? centerState.textContent : fresh && preparedRuntimeMessage(st);
        centerState.textContent =
          lineLabels[lineSummary.reason] + (observed ? ' · ' + observed : '');
      }
      centerState.className = running && !attention ? 'rp-center-ok' : 'rp-help';
      var summary = centerState.parentNode && centerState.parentNode.parentNode;
      if (summary && summary.setAttribute)
        summary.setAttribute(
          'data-tone',
          attention ? 'warning' : running ? 'success' : fresh ? 'info' : 'warning'
        );
      var valid = observationCurrent(exitObservation, st);
      centerCountry.textContent = valid
        ? _('本次观测出口地区：') +
          countryName(exitObservation.country) +
          ' (' +
          exitObservation.country +
          ')'
        : exitObservation
          ? _('○ 地区观测已过期或线路改变，可重新检测')
          : _('○ 出口地区尚未检测');
      var cfg = workers.authorization();
      centerWarpAuth.textContent = registeredHere
        ? _('✓ 本次 WARP 注册成功')
        : setupRuntime?.registration_files_present
          ? _('本机有 WARP 注册记录')
          : catalog.skipped
            ? _('○ 本页未读取 WARP 注册状态')
            : _('○ WARP 注册待确认');
      centerAPIAuth.textContent =
        cfg && cfg.configured ? _('✓ API 令牌已保存') : _('○ API 尚未读取');
      warpInfo.textContent =
        warpState && warpState.state === 'available'
          ? _('读取到的客户端协议：') +
            warpState.protocol +
            ' · ' +
            ({
              organization: _('组织策略'),
              local_policy: _('本机管理配置'),
              local: _('客户端设置'),
              mdm: _('本机管理文件'),
              routepilot: _('本路由器配置'),
              external_mdm: _('外部管理文件')
            }[warpState.source] || _('来源待确认')) +
            ' · ' +
            warpState.message
          : _('尚未读取到主线路协议信息；新安装先完成本组登录。');
      var labels = {
        advanced: catalog.available ? _('账户可读取') : _('账户待确认'),
        basic:
          lineLabels[lineSummary.reason] ||
          (running && st.applied_nonce && st.applied_nonce === saved.nonce
            ? _('已保存的设置生效中')
            : _('待确认')),
        devices:
          uci.get('routepilot', 'main', 'scope') === 'lan'
            ? _('已保存范围为「局域网」。该范围生效期间逐设备策略暂停，切回按设备选择后恢复。')
            : _('已启用 %s/8 条设备策略。').replace(
                '%s',
                String(enabledPolicies(uci.sections('routepilot', 'policy')))
              ) + _('逐台选择分流模式，启用的设备共用所选代理出口。'),
        dns: dns.running(st) ? _('DNS 运行中') : _('DNS 待确认'),
        workers:
          running && st.backend === 'worker'
            ? _('备用运行中')
            : workers.hasConfiguredBackup()
              ? _('已配置，未接管')
              : _('未配置')
      };
      Object.keys(centerGroupBadges || {}).forEach(function (k) {
        centerGroupBadges[k].textContent = labels[k] || '';
      });
      centerRefresh.disabled = !!centerReads['warp-info'];
      centerRefresh.textContent = centerRefresh.disabled ? _('正在读取协议…') : _('读取当前协议');
      centerObserve.disabled = !!centerReads['exit-observe'] || !running;
      centerObserve.textContent = centerReads['exit-observe']
        ? _('正在检测地区…')
        : _('检测出口地区');
      centerObservationHelp.textContent = running ? '' : _('线路运行后可检测地区。');
    }
    function centerRead(action) {
      if (centerReads[action]) return centerReads[action];
      centerReads[action] = command(action)
        .then(function (raw) {
          var result = JSON.parse(raw);
          if (!isCurrentView()) return;
          if (action === 'warp-info') warpState = result;
          else exitObservation = result;
        })
        .catch(function (e) {
          notify(e.message, true);
        })
        .finally(function () {
          delete centerReads[action];
          if (!isCurrentView()) return;
          if (center) updateCenter();
          updateFirstSetup();
        });
      if (center) updateCenter();
      updateFirstSetup();
      return centerReads[action];
    }
    var centerRefresh = E(
      'button',
      {
        class: 'btn',
        click: function () {
          return centerRead('warp-info');
        }
      },
      _('读取当前协议')
    );
    var centerObserve = E(
      'button',
      {
        class: 'btn',
        'aria-describedby': 'imok-exit-check-help',
        click: function () {
          return centerRead('exit-observe');
        }
      },
      _('检测出口地区')
    );
    var centerGroups = {},
      centerGroupBadges = {};
    function centerGroup(id, title, description, children) {
      var state = (centerGroupBadges[id] =
          id === 'basic' ? routeState : E('span', { class: 'rp-group-state' })),
        body =
          id === 'basic' || (!description && id === 'endpoint')
            ? []
            : [
                pageShared.statusBar(
                  'info',
                  description ? [state, E('span', {}, description)] : [state],
                  'rp-group-status'
                )
              ];
      var box = E(
        'section',
        {
          class: 'rp-center-group imok-settings-section',
          id: 'rp-center-' + id,
          'aria-label': title
        },
        E('div', { class: 'rp-center-body' }, body.concat(children.filter(Boolean)))
      );
      centerGroups[id] = box;
      return box;
    }
    var endpoint = pageEndpoint.create({
      boundRequest,
      command,
      feedback,
      fs,
      notify,
      showImokModal,
      ui,
      when,
      getStatus: function () {
        return wizardStatus;
      }
    });
    self.explainRoute = (payload) => submitInput('rules-input', 'route-explain', payload);
    self.readCoordination = async () => {
      const data = JSON.parse(await command('coordinator-status'));
      if (!['active', 'shadow'].includes(data.mode) || typeof data.confirmed !== 'boolean')
        throw Error(_('未确认调度方式，请刷新核对'));
      return data;
    };
    self.setCoordination = async (mode, previous) => {
      const request = boundRequest({ mode, previous });
      await fs.write('/var/run/routepilot/endpoint-input', request.text, 384);
      const result = JSON.parse(await command('coordinator-mode', request.token));
      if (result.request_id !== request.id || result.mode !== mode)
        throw Error(_('未确认调度方式，请刷新核对'));
      return result;
    };
    self.panelState = function () {
      return {
        status: wizardStatus,
        test: wizardTest,
        config: wizardConfig(),
        packageVersion: buildInfo.package,
        exit: directoryLabel(null, catalog),
        registered: registeredHere || setupRuntime?.registration_files_present,
        catalog: catalog,
        endpoint: endpoint.snapshot(),
        warp: warpState
      };
    };
    function buildCenter(node, force) {
      if (centerComposed === node && !force) return [node];
      function fields(group) {
        return E(
          'div',
          {},
          centerFields[group]
            .map(function (o) {
              return node.querySelector('[id="cbi-routepilot-main-' + o.option + '"]');
            })
            .filter(Boolean)
        );
      }
      function selectFields(keys) {
        return keys
          .map(function (key) {
            return node.querySelector('[id="cbi-routepilot-main-' + key + '"]');
          })
          .filter(Boolean);
      }
      var guide = node.querySelector('.rp-account-guide'),
        protocol = node.querySelector('[id="cbi-routepilot-main-warp_protocol"]');
      var top = pageShared.statusBar(
        'info',
        [
          E('div', { class: 'rp-summary-connection' }, [
            centerState,
            page === 'workers'
              ? centerAuth
              : E('div', { class: 'rp-auth-badges' }, [centerWarpAuth, centerCountry])
          ]),
          E('div', { class: 'rp-summary-actions', title: _('只读检测，不切换出口') }, [
            centerObserve,
            centerObservationHelp
          ])
        ],
        'rp-center-summary'
      );
      updateCenter();
      var groups = [
        E(
          'nav',
          { class: 'rp-section-nav', 'aria-label': _('Cloudflare 设置页面') },
          pages
            .filter(function (p) {
              return sectionGroups[p[0]];
            })
            .map(function (p) {
              return E(
                'a',
                {
                  class: 'btn',
                  href: base + '/cloudflare/' + p[0],
                  'aria-current': p[0] === page ? 'page' : null
                },
                p[1]
              );
            })
        ),
        top
      ];
      if (['account', 'routing', 'devices', 'endpoint'].includes(page)) groups.push(setupGuide);
      if (pageGroup === 'advanced')
        groups.push(
          pageAccount.render(
            centerGroup,
            panel,
            protocol,
            warpInfo,
            centerRefresh,
            guide,
            node.querySelector('[id="cbi-routepilot-main-warp_memory_recovery"]'),
            node.querySelector('[id="cbi-routepilot-main-warp_daily_rebuild"]')
          ),
          protocolComparison.render(panel)
        );
      if (pageGroup === 'endpoint')
        groups.push(pageEndpoint.render(centerGroup, panel, endpoint.details, endpoint.card));
      if (pageGroup === 'basic')
        groups.push(pageRouting.render(centerGroup, panel, selectFields, routeState, routeOptions));
      if (pageGroup === 'devices') {
        var devicePage = pageDevices.render(panel, centerDeviceNode, function () {
          return pageDevices.renderUsage({ bytes, fs, helpDetails, isCurrentView, panel });
        });
        centerGroupBadges.devices = devicePage.scopeHint;
        deviceLeaseHint = devicePage.leaseHint;
        if (context.embedded)
          context.embedded.deviceTools({ devicePage, uci, base, ui, command, isCurrentView });
        groups.push(devicePage.panel, devicePage.usage);
      }
      if (pageGroup === 'dns')
        groups.push(
          pageDns.render(
            centerGroup,
            panel,
            fields,
            dns.cacheCard,
            dns.testCard,
            dns.renderBootstrap(selectFields),
            dns.renderLanCandidates(),
            dnsDraft && dnsDraft.panel
          )
        );
      if (pageGroup === 'workers') groups.push(workers.render(centerGroup));
      groups.push(
        pageShared.statusBar(
          'info',
          [
            page === 'endpoint'
              ? _('本页使用各操作按钮单独提交；只保存同步间隔不会重连，应用入口可能重连。')
              : page === 'workers'
                ? _('完成独立检测后，点击「手动启用备用」切换线路。')
                : _('页面底部“保存并应用”只提交本页设置；读取、检测和清缓存不会提交编辑。')
          ],
          'rp-save-hint'
        )
      );
      var nativeTabs = document.querySelector && document.querySelector('#tabmenu');
      if (nativeTabs && groups[0].querySelectorAll) {
        var nativeLinks = Array.from(nativeTabs.querySelectorAll('a')).map(function (a) {
          return new URL(a.getAttribute('href'), window.location.href).pathname;
        });
        var pluginLinks = Array.from(groups[0].querySelectorAll('a'));
        if (
          pluginLinks.length &&
          pluginLinks.every(function (a) {
            return nativeLinks.includes(
              new URL(a.getAttribute('href'), window.location.href).pathname
            );
          })
        )
          groups.shift();
      }
      node.replaceChildren.apply(node, groups);
      pageShared.decorateFields(node);
      centerComposed = node;
      updateCenter();
      if (page === 'workers') {
        workers.updateProgress();
      }
      return [node];
    }
    if (
      (ruleSection === 'sources' || ruleSection === 'custom') &&
      typeof m.renderContents === 'function'
    ) {
      var renderRules = m.renderContents.bind(m);
      m.renderContents = function () {
        return renderRules.apply(null, arguments).then(function (node) {
          return pageShared.decorateFields(
            pageRules.renderForm(node, ruleSection, rules.names, panel)
          );
        });
      };
    }

    if (center && typeof m.renderContents === 'function') {
      var renderMap = m.renderContents.bind(m);
      m.renderContents = function () {
        return renderMap.apply(null, arguments).then(function (node) {
          buildCenter(node, true);
          return node;
        });
      };
    }

    var content =
      page === 'backup'
        ? [backupCard]
        : pageRules.render(
            ruleSection,
            rules.nav,
            rules.legacyCard,
            rules.statusCard,
            rules.sourcesIntro,
            rules.browser,
            rules.customIntro
          );
    return (center || formPage ? m.render() : Promise.resolve(null)).then(function (node) {
      if (center) {
        content = buildCenter(node);
      } else if (node) {
        var title = node.querySelector('h2');
        if (title) title.remove();
        if (typeof node.querySelectorAll === 'function')
          Array.prototype.forEach.call(node.querySelectorAll('h3'), function (heading) {
            if (heading.textContent.trim() === pageInfo[1]) heading.remove();
          });
        var intro = node.querySelector('.cbi-map-descr');
        if (intro) intro.remove();
        content.push(node);
      }
      setupRendered = true;
      startInitialAccountRead();
      if (ruleDataPage)
        Promise.resolve().then(function () {
          return rules.read(true);
        });
      if (page === 'endpoint')
        Promise.resolve().then(function () {
          if (isCurrentView()) return endpoint.initialize();
        });
      var diagnostics =
        page === 'overview'
          ? E(
              'details',
              {
                class: 'rp-stat-details',
                id: 'imok-network-diagnostics',
                open: window.location.hash === '#imok-network-diagnostics' ? true : null
              },
              [
                E('summary', {}, _('检测与测速')),
                E('div', { class: 'imok-settings-pair imok-network-tests' }, [
                  speed.render(panel),
                  testCard
                ]),
                E('details', { class: 'rp-stat-details' }, [
                  E('summary', {}, _('UDP 接收观测与内部名称')),
                  receiveCard,
                  panel(_('内部名称对照'), null, [
                    E('dl', {}, [
                      E('dt', {}, _('包名')),
                      E('dd', {}, 'luci-app-routepilot'),
                      E('dt', {}, _('配置名')),
                      E('dd', {}, 'routepilot'),
                      E('dt', {}, _('规则与状态目录')),
                      E('dd', {}, '/etc/routepilot · /var/run/routepilot'),
                      E('dt', {}, _('策略路由表')),
                      E('dd', {}, '51990'),
                      E('dt', {}, _('nft 分流与保护')),
                      E('dd', {}, 'inet routepilot · inet routepilot_egress_guard')
                    ])
                  ])
                ])
              ]
            )
          : null;
      if (diagnostics && window.addEventListener)
        window.addEventListener('hashchange', function openDiagnostics() {
          if (!isCurrentView()) {
            window.removeEventListener('hashchange', openDiagnostics);
          } else if (window.location.hash === '#imok-network-diagnostics') {
            diagnostics.open = true;
          }
        });
      var layout = E('div', { class: 'rp-layout', 'data-page': page }, [
        E('link', { rel: 'stylesheet', href: L.resource(imokStylesheet) }),
        E('div', { class: 'rp-header' }, [
          E('span', { class: 'rp-brand' }, 'imOK'),
          E('h2', {}, pageInfo[1]),
          E('p', { class: 'rp-caption' }, pageInfo[2])
        ]),
        E(
          'div',
          { class: 'rp-page-content' },
          page === 'overview'
            ? pageOverview.render(
                overview.hero,
                overview.traffic,
                overview.nodes,
                overview.quick,
                protectionHistory,
                connectionHistory,
                overview.version,
                diagnostics
              )
            : content
        )
      ]);
      if (dashboard) layout.appendChild(overview.panels);
      return finishPage(layout);
    });
  }
});
