'use strict';
'require baseclass';

return baseclass.extend({
  render: function (panel, command, notify, boundRequest, fs, uci) {
    const mainFields = new Set(
      'enabled preparing organization backend scope exit warp_protocol warp_memory_recovery warp_daily_rebuild lan_interface lan_interfaces lan_network lan_mode bypass_clients ipv6_mode ipv6_proxy_exits dns_domestic dns_foreign dns_transport dns_cache warp_dns_mode warp_dns_pinned warp_dns_custom update_hours china_url china_domains_url gfw_url whitelist_url custom_direct_domains custom_proxy_domains custom_direct_ips custom_proxy_ips vnet_default vnet_seoul vnet_usa expected_default expected_seoul expected_usa'.split(
        ' '
      )
    );
    const policyFields = new Set('enabled name ip mac mode egress_guard ipv6_mode'.split(' '));
    function filterSections(sections) {
      let skipped = 0;
      for (const row of sections) {
        const main = row['.type'] === 'main';
        for (const key of Object.keys(row)) {
          if (
            key === '.type' ||
            key === '.name' ||
            (main ? mainFields : policyFields).has(key) ||
            (main && /^expected_[a-f0-9]{32}$/.test(key))
          )
            continue;
          delete row[key];
          if (key !== '.anonymous' && key !== '.index') skipped++;
        }
      }
      return skipped;
    }
    function backup(personal = false) {
      return command(personal ? 'personal-export' : 'settings-export')
        .then(function (raw) {
          var b = new Blob([raw], { type: 'application/json' }),
            u = URL.createObjectURL(b);
          E('a', {
            href: u,
            download: personal ? 'imOK-personal-rules.json' : 'routepilot-settings-v3.json'
          }).click();
          URL.revokeObjectURL(u);
        })
        .catch(function (e) {
          notify([_('配置导出失败。'), e.message, _('请核对提示后重试。')].join(' '), true);
        });
    }
    var selection = 0,
      selected = null,
      importing = false;
    var preview = E('p', { role: 'status' });
    var confirm = E(
      'button',
      { class: 'btn cbi-button-action', disabled: true, click: restore },
      _('确认替换设置并关闭接管')
    );
    var cancel = E('button', { class: 'btn', disabled: true, click: reset }, _('取消导入'));
    var input = E('input', {
      type: 'file',
      accept: '.json',
      change: function (ev) {
        return selectFile(ev.target.files[0]);
      }
    });
    const strategy = E('select', { 'aria-label': _('个人规则导入方式'), hidden: true }, [
      E('option', { value: 'merge' }, _('合并，冲突时停止')),
      E('option', { value: 'replace' }, _('替换全部个人规则'))
    ]);
    function clearStrategy() {
      strategy.onchange = null;
      strategy.hidden = true;
      strategy.value = 'merge';
      confirm.textContent = _('确认替换设置并关闭接管');
    }
    function reset() {
      clearStrategy();
      selection++;
      selected = null;
      input.value = '';
      confirm.disabled = cancel.disabled = true;
      preview.textContent = '';
    }
    function selectFile(file) {
      if (importing) return;
      clearStrategy();
      var revision = ++selection;
      selected = null;
      confirm.disabled = true;
      cancel.disabled = !file;
      preview.textContent = '';
      if (!file) return;
      if (file.size > 262144) {
        preview.textContent = _('备份文件超过 256 KiB');
        return;
      }
      return file
        .text()
        .then(async function (raw) {
          if (revision !== selection) return;
          const schema = JSON.parse(await command('settings-schema'));
          if (revision !== selection) return;
          if (!schema.base_revision || !schema.enums) throw Error();
          var backup = JSON.parse(raw);
          if (backup?.format === 'routepilot-personal-v1') {
            if (!schema.personal_revision || !backup.rules || !backup.revision) throw Error();
            const counts = ['china', 'china_domains', 'gfw', 'whitelist'].reduce(
              (sum, k) => sum + backup.rules[k].added.length + backup.rules[k].excluded.length,
              0
            );
            const current = JSON.parse(await command('personal-export'));
            if (revision !== selection) return;
            if (current.revision !== schema.personal_revision) throw Error();
            let added = 0,
              removed = 0,
              conflicts = 0;
            for (const k of ['china', 'china_domains', 'gfw', 'whitelist']) {
              for (const field of ['added', 'excluded']) {
                const old = new Set(current.rules[k][field]);
                const opposite = new Set(
                  current.rules[k][field === 'added' ? 'excluded' : 'added']
                );
                const incoming = new Set(backup.rules[k][field]);
                for (const v of incoming) {
                  if (!old.has(v)) added++;
                  if (opposite.has(v)) conflicts++;
                }
                for (const v of old) if (!incoming.has(v)) removed++;
              }
            }
            strategy.onchange = () => {
              const replace = strategy.value === 'replace';
              preview.textContent = [
                _('个人规则条数') + ' ' + counts,
                '+' + added,
                '−' + (replace ? removed : 0),
                _('合并冲突') + ' ' + (replace ? 0 : conflicts),
                _('需先关闭接管。只处理个人新增和排除，替换将移除本机原有个人规则。')
              ].join(' · ');
              confirm.disabled = !replace && conflicts > 0;
            };
            backup.base_revision = schema.personal_revision;
            strategy.hidden = false;
            confirm.textContent = _('确认导入个人规则');
            selected = backup;
            strategy.onchange();
            return;
          }
          if (
            !backup ||
            !['routepilot-masque-v2', 'routepilot-masque-v3'].includes(backup.format) ||
            !Array.isArray(backup.sections) ||
            backup.sections.length > 64
          )
            throw Error();
          var main = backup.sections.filter(function (s) {
            return s && s['.type'] === 'main';
          });
          var policies = backup.sections.filter(function (s) {
            return s && s['.type'] === 'policy';
          });
          if (
            main.length !== 1 ||
            main[0]['.name'] !== 'main' ||
            policies.length + 1 !== backup.sections.length
          )
            throw Error();
          var enabled = policies.filter(function (s) {
            return s.enabled === '1';
          }).length;
          preview.textContent = [
            _('备份范围'),
            main[0].scope === 'lan' ? _('所选局域网') : _('按设备选择'),
            _('设备策略') + ' ' + policies.length + _(' 条，其中原启用 ') + enabled + _(' 条'),
            _('导入后总开关及所有设备策略均关闭。IPv6 策略随配置恢复，开启前请核对保护和出口。'),
            backup.endpoint?.recovery === true
              ? _(
                  '智能优选将暂存，请在连接入口确认启用。个人规则排除、登录身份和备用凭据需单独核对。'
                )
              : _('入口偏好仅暂存。个人规则排除、登录身份和备用凭据需单独核对。')
          ].join(' · ');
          const skipped = filterSections(backup.sections);
          if (skipped) preview.textContent += ' · ' + _('已排除不支持的配置字段') + ' × ' + skipped;
          for (const s of backup.sections) {
            for (const [field, value] of Object.entries(s)) {
              const choices = schema.enums[s['.type']]?.[field];
              if (
                (choices && !choices.includes(value)) ||
                (typeof value !== 'string' &&
                  !(schema.lists.includes(field) && Array.isArray(value)))
              ) {
                preview.textContent = _('无法导入，请核对设置字段') + ' ' + field;
                return;
              }
            }
          }
          const changed = Object.keys(main[0]).filter(
            (k) =>
              !k.startsWith('.') &&
              JSON.stringify(main[0][k]) !== JSON.stringify(uci.get('routepilot', 'main', k))
          );
          preview.textContent +=
            ' · ' +
            _('与本机不同的主配置字段') +
            ' ' +
            (changed.join('、') || _('无')) +
            ' · ' +
            _('接口、设备地址、出口及规则需在本机重新核对。');
          backup.base_revision = schema.base_revision;
          selected = backup;
          confirm.disabled = false;
        })
        .catch(function () {
          if (revision === selection)
            preview.textContent = _('无法预览该备份，请选择有效的 v2/v3 设置文件。');
        });
    }
    function restore() {
      if (!selected || importing) return;
      importing = true;
      input.disabled = confirm.disabled = cancel.disabled = true;
      const personal = selected.format === 'routepilot-personal-v1';
      if (personal) selected.strategy = strategy.value;
      strategy.disabled = true;
      var importRequest;
      return Promise.resolve()
        .then(function () {
          importRequest = boundRequest(selected);
          return fs.write('/var/run/routepilot/settings-import-input', importRequest.text, 384);
        })
        .then(function () {
          return command(personal ? 'personal-import' : 'settings-import', importRequest.token);
        })
        .then(function (raw) {
          var result = JSON.parse(raw);
          if (!result.imported || result.request_id !== importRequest.id)
            throw Error(_('未收到本次导入确认'));
          if (personal) return;
          return uci.unload('routepilot');
        })
        .then(function () {
          if (personal) return;
          return uci.load('routepilot');
        })
        .then(function () {
          if (personal) {
            notify(_('个人规则已导入，请在规则管理中核对。'));
            return;
          }
          notify(
            _(
              '已导入并保持关闭。请刷新页面；入口偏好需核对后单独保存应用，登录和备用凭据需另行配置。'
            )
          );
        })
        .catch(function (e) {
          notify(
            [_('导入结果未确认。'), e.message, _('请刷新页面核对配置后再重试。')].join(' '),
            true
          );
        })
        .finally(function () {
          importing = false;
          strategy.disabled = false;
          input.disabled = false;
          reset();
        });
    }
    return E('div', { class: 'imok-settings-pair imok-backup-layout' }, [
      panel(_('导出配置'), _('下载 v3 配置备份。'), [
        E('button', { class: 'btn', click: () => backup() }, _('导出配置')),
        E(
          'button',
          { class: 'btn imok-personal-export', click: () => backup(true) },
          _('导出个人规则')
        ),
        E('details', { class: 'rp-help' }, [
          E('summary', {}, _('备份范围')),
          E(
            'p',
            {},
            _(
              '包含账户组织名称、协议、出口、接管范围、设备策略、DNS、规则来源与更新间隔、自定义分流和主线路入口偏好。'
            )
          ),
          E(
            'p',
            {},
            _(
              '请单独保留个人规则新增和排除、WARP 更新检查频率、运行环境、下载规则和历史统计，以及路由器身份、API 令牌、备用节点凭据、客户端独立身份及私密订阅凭据。'
            )
          )
        ])
      ]),
      panel(_('导入与恢复'), _('先预览文件，确认后替换本机设置。'), [
        E('label', { class: 'imok-import-field' }, [_('选择配置文件'), input]),
        preview,
        strategy,
        E('div', { class: 'rp-backup-actions' }, [confirm, cancel]),
        E('p', {}, _('导入后请核对入口偏好，再启用分流。')),
        E(
          'p',
          { class: 'rp-help' },
          _(
            '支持 v2/v3 JSON 和独立个人规则。文件上限 256 KiB，主配置加设备最多 64 节，最多同时启用 8 条设备策略。'
          )
        )
      ])
    ]);
  }
});
