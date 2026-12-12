'use strict';
'require baseclass';

return baseclass.extend({
  render: function (panel, command, notify, boundRequest, fs, uci) {
    function backup() {
      return command('settings-export')
        .then(function (raw) {
          var b = new Blob([raw], { type: 'application/json' }),
            u = URL.createObjectURL(b);
          E('a', { href: u, download: 'routepilot-settings-v3.json' }).click();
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
    function reset() {
      selection++;
      selected = null;
      input.value = '';
      confirm.disabled = cancel.disabled = true;
      preview.textContent = '';
    }
    function selectFile(file) {
      if (importing) return;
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
        .then(function (raw) {
          if (revision !== selection) return;
          var backup = JSON.parse(raw);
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
            _('入口偏好仅暂存。个人规则排除、登录身份和备用凭据需单独核对。')
          ].join(' · ');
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
      var importRequest;
      return Promise.resolve()
        .then(function () {
          importRequest = boundRequest(selected);
          return fs.write('/var/run/routepilot/settings-import-input', importRequest.text, 384);
        })
        .then(function () {
          return command('settings-import', importRequest.token);
        })
        .then(function (raw) {
          var result = JSON.parse(raw);
          if (!result.imported || result.request_id !== importRequest.id)
            throw Error(_('未收到本次导入确认'));
          return uci.unload('routepilot');
        })
        .then(function () {
          return uci.load('routepilot');
        })
        .then(function () {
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
          input.disabled = false;
          reset();
        });
    }
    return E('div', { class: 'imok-settings-pair imok-backup-layout' }, [
      panel(_('导出配置'), _('下载 v3 配置备份。'), [
        E('button', { class: 'btn', click: backup }, _('导出配置')),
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
        E('div', { class: 'rp-backup-actions' }, [confirm, cancel]),
        E('p', {}, _('导入后请核对入口偏好，再启用分流。')),
        E(
          'p',
          { class: 'rp-help' },
          _(
            '支持 v2/v3 JSON，文件上限 256 KiB。导出前会检查可导入性，超过上限会明确报错，不截断设置。'
          )
        )
      ])
    ]);
  }
});
