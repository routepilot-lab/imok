'use strict';
'require baseclass';

return baseclass.extend({
  render: function (centerGroup, panel, endpointDetails, endpointCard) {
    return centerGroup('endpoint', _('主线路入口'), '', [
      E('div', { class: 'imok-settings-pair imok-entry-layout' }, [
        panel(
          _('当前入口与最近结果'),
          _('读取状态不会提交编辑。'),
          [endpointDetails],
          'imok-readonly-panel'
        ),
        endpointCard
      ])
    ]);
  },
  create: function ({
    boundRequest,
    command,
    feedback,
    fs,
    notify,
    showImokModal,
    ui,
    when,
    getStatus
  }) {
    var endpointBase = {};
    var endpointLoaded = false,
      endpointBusy = false,
      endpointDirty = false,
      hoursDirty = false,
      editVersion = 0,
      hoursVersion = 0,
      endpointView = null,
      endpointTracking = null,
      unconfirmed = null,
      lastRead = 0,
      recoveryTracking = null;
    var endpointMode = E('select', { class: 'cbi-input-select' }, [
      E('option', { value: 'auto' }, _('默认：官方自动')),
      E('option', { value: 'smart' }, _('智能优选与故障切换')),
      E('option', { value: 'candidate' }, _('固定：从官方候选选择')),
      E('option', { value: 'custom' }, _('手写：自定义 IPv4 入口')),
      E('option', { value: 'preserve' }, _('保留当前'))
    ]);
    var endpointAddress = E('input', {
      class: 'cbi-input-text',
      type: 'text',
      placeholder: 'IPv4:端口'
    });
    var endpointHours = E(
      'select',
      { class: 'cbi-input-select' },
      [0, 6, 12, 24, 72, 168].map(function (h) {
        return E('option', { value: String(h) }, h ? String(h) + _(' 小时') : _('关闭定期读取'));
      })
    );
    var endpointCandidates = E('select', { class: 'cbi-input-select' }, [
      E('option', { value: '' }, _('读取后选择候选'))
    ]);
    var endpointResult = E(
      'p',
      { class: 'imok-entry-result', 'aria-live': 'polite' },
      _('正在读取入口设置…')
    );
    var endpointDetails = E('div', {}),
      endpointModeHelp = E('p', { class: 'rp-help', 'aria-live': 'polite' });
    var endpointCandidateField = E('label', { class: 'rp-cloud-field' }, [
      E('span', {}, _('固定候选入口（尚未逐项测速）')),
      endpointCandidates
    ]);
    var endpointCustomField = E('label', { class: 'rp-cloud-field' }, [
      E('span', {}, _('手写 IPv4:端口（自定义未经检测）')),
      endpointAddress
    ]);
    function updateEndpointMode() {
      var mode = endpointMode.value;
      endpointCandidateField.hidden = mode !== 'candidate';
      endpointCandidates.disabled = mode !== 'candidate';
      endpointCustomField.hidden = mode !== 'custom';
      endpointAddress.disabled = mode !== 'custom';
      if (mode === 'preserve') {
        endpointModeHelp.textContent = _(
          '保持客户端当前入口，不清除或固定地址。确认后不启用智能切换。'
        );
        return;
      }
      if (mode === 'smart') {
        endpointModeHelp.textContent = _(
          '应用后先保留当前入口。MASQUE 每 30 分钟测量候选，稳定时不切换。持续断线 30 秒后优先尝试其他 IP，连接并核对原出口后才恢复接管。'
        );
        return;
      }
      endpointModeHelp.textContent =
        mode === 'candidate'
          ? _(
              '选择官方客户端本地候选中的一个 IPv4 入口。应用并检测后固定使用；失败将尝试恢复并验证原入口。定期同步候选不会自动更换固定入口。'
            )
          : mode === 'custom'
            ? _(
                '填写公网 IPv4:端口，例如 162.159.197.2:8443。应用并检测后固定使用；自定义地址不保证可用，失败将尝试恢复并验证原入口。'
              )
            : _(
                '无需选择或填写 IP。应用并检测后清除现有固定入口，由官方客户端管理入口；失败将尝试恢复并验证原设置。'
              );
    }
    function editedEntry() {
      editVersion++;
      endpointDirty = true;
      updateEndpointMode();
    }
    [endpointMode, endpointAddress, endpointCandidates].forEach(function (el) {
      el.addEventListener('change', editedEntry);
    });
    endpointAddress.addEventListener('input', editedEntry);
    endpointHours.addEventListener('change', function () {
      hoursVersion++;
      hoursDirty = true;
    });
    function acknowledgeEntry(request, saved) {
      const cfg = saved.settings;
      const input = request.payload;
      // A manual port may have been normalized by the backend.
      const address = input.address.replace(/:0+(?=[0-9])/, ':');
      if (
        !cfg || !saved.preference_tag || cfg.revision !== request.id || cfg.staged ||
        cfg.mode !== input.mode || cfg.address !== address || cfg.recovery !== input.recovery ||
        ('hours' in input && cfg.hours !== input.hours)
      ) return false;
      endpointDirty = request.edit !== editVersion;
      hoursDirty = request.hours !== hoursVersion;
      endpointBase.tag = saved.preference_tag;
      if (!hoursDirty || 'hours' in input) endpointBase.hours = cfg.hours;
      if (!hoursDirty) endpointHours.value = String(cfg.hours);
      endpointTracking = { revision: request.id, started: Date.now() };
      unconfirmed = null;
      return true;
    }
    function uncertainMessage() {
      return _('本次保存结果未确认，请重新读取并核对设置，勿重复提交。');
    }
    function showEndpoint(v) {
      // A later manual read can also resolve a lost reply. Never replay the write.
      if (unconfirmed) acknowledgeEntry(unconfirmed, v);
      endpointView = v;
      lastRead = Date.now();
      var restoreFields = !endpointDirty && !unconfirmed,
        preferred = restoreFields
          ? v.settings.mode === 'manual'
            ? v.settings.address
            : ''
          : endpointCandidates.value;
      // A user can begin typing before the very first read completes.
      if (!endpointLoaded || restoreFields) endpointBase.tag = v.preference_tag;
      if (restoreFields) {
        endpointMode.value =
          v.settings.mode === 'preserve'
            ? 'preserve'
            : v.settings.recovery || v.settings.staged_recovery
              ? 'smart'
              : preferred
                ? ((v.candidates && v.candidates.entries) || []).indexOf(preferred) >= 0
                  ? 'candidate'
                  : 'custom'
                : 'auto';
        endpointAddress.value = preferred || '';
      }
      if (!endpointLoaded || !hoursDirty) endpointBase.hours = v.settings.hours;
      if (!hoursDirty) endpointHours.value = String(v.settings.hours);
      endpointLoaded = true;
      updateEndpointMode();
      var c = v.candidates || {},
        r = v.collection || {},
        a = v.application || {},
        available = v.capability && v.capability.supported;
      endpointCandidates.replaceChildren(E('option', { value: '' }, _('选择候选入口')));
      (c.entries || []).forEach(function (addr) {
        endpointCandidates.appendChild(
          E(
            'option',
            {
              value: addr,
              disabled:
                addr.charAt(0) === '[' || (v.eligible && !v.eligible.includes(addr)) ? true : null
            },
            addr + (addr.charAt(0) === '[' ? _(' · 当前环境不支持 IPv6') : '')
          )
        );
      });
      const missing = preferred && !(c.entries || []).includes(preferred);
      if (!restoreFields && missing)
        endpointCandidates.appendChild(E('option', { value: preferred, disabled: true },
          preferred + _(' · 候选已变化，请重新选择')));
      endpointCandidates.value = restoreFields && missing ? '' : preferred;
      endpointDetails.replaceChildren(
        E(
          'p',
          {},
          _('客户端配置的固定入口：') +
            (v.override_observed
              ? v.configured_override || _('未固定，交给官方客户端')
              : _('暂不能确认'))
        ),
        E('p', {}, _('配置入口不等于实际远端观测；自定义地址未经检测。')),
        E(
          'p',
          {},
          _('最近读取：') +
            (r.checked_at ? when(r.checked_at) : _('尚未读取')) +
            ' · ' +
            (r.message || _('默认每24小时读取客户端本地候选'))
        ),
        E(
          'p',
          {},
          _('最近成功：') +
            (c.collected_at ? when(c.collected_at) : _('无')) +
            ' · ' +
            _('源配置时间：') +
            (c.source_mtime ? when(c.source_mtime) : _('未知'))
        ),
        E(
          'p',
          {},
          available
            ? _('当前客户端支持入口 set/reset。')
            : _('客户端能力尚未确认，暂不能应用入口。')
        )
      );
      var guide = v.network_reference;
      if (guide && guide.doh) {
        endpointDetails.appendChild(
          E(
            'p',
            {},
            _('Cloudflare 官方 IPv4 地址') +
              ' · ' +
              (guide.updated_at ? when(guide.updated_at) : _('内置参考')) +
              ' · ' +
              (!v.settings.hours
                ? _('定期更新已关闭')
                : guide.failed
                  ? _('上次更新失败，保留原列表')
                  : _('每 6 小时核对官方地址'))
          )
        );
        endpointDetails.appendChild(
          E('p', {}, 'MASQUE · ' + guide.masque + ' / WireGuard · ' + guide.wireguard)
        );
        endpointDetails.appendChild(
          E('p', {}, _('加密 DNS（仅供参考）') + ' · ' + guide.doh.join('、'))
        );
      }
      if (v.settings.recovery) {
        var survey = v.automatic || {},
          choices = survey.ranked || [];
        var labels = {
          busy: _('已有测量任务，等待重试'),
          deferred: _('等待恢复窗口'),
          paused: _('等待 MASQUE 主线路就绪'),
          changed: _('入口已被外部修改，暂停自动切换'),
          empty: _('等待同步 IPv4 候选'),
          measuring: _('正在测量备用入口'),
          ready: _('备用入口已排序'),
          standby: _('仅有未测量的备用端口'),
          unavailable: _('暂时没有合格的备用入口'),
          unconfirmed: _('线路状态或原出口未确认，未切换'),
          switching: _('正在验证备用入口'),
          verified: _('已验证备用入口和原出口'),
          restored: _('已恢复原入口设置'),
          error: _('测量或校验失败，将稍后重试')
        };
        endpointDetails.appendChild(
          E(
            'p',
            {},
            _('智能优选与故障切换') +
              ' · ' +
              (labels[survey.state] || _('等待首次测量')) +
              (survey.checked_at ? ' · ' + when(survey.checked_at) : '')
          )
        );
        if (survey.extra && survey.extra.length)
          endpointDetails.appendChild(
            E('p', {}, _('补充候选（非客户端下发）') + ' · ' + survey.extra.join('、'))
          );
        if (survey.fallback && survey.fallback.length)
          endpointDetails.appendChild(
            E('p', {}, _('仅故障时尝试，尚未验证的 UDP 入口') + ' · ' + survey.fallback.join('、'))
          );
        if (choices.length)
          endpointDetails.appendChild(
            E(
              'p',
              {},
              _('最近一次自动测量') +
                ' · ' +
                (survey.transport === 'quic'
                  ? _('QUIC 握手')
                  : survey.transport === 'tls'
                    ? _('TLS 初筛，尚未验证隧道')
                    : _('TCP 初筛，尚未验证隧道')) +
                ' · ' +
                choices
                  .slice(0, 3)
                  .map(function (row) {
                    return (
                      row.address +
                      ' · ' +
                      row.median_ms +
                      ' ms (' +
                      (row.attempts - row.failed) +
                      '/' +
                      row.attempts +
                      ')'
                    );
                  })
                  .join(' / ')
            )
          );
        if (survey.cooling && survey.cooling.length)
          endpointDetails.appendChild(
            E('p', {}, _('暂缓使用') + ' · ' + survey.cooling.join('、'))
          );
        if (a.automatic && a.time)
          endpointDetails.appendChild(
            E('p', {}, when(a.time) + ' · ' + (a.attempted || a.target || ''))
          );
      }
      var message = v.settings.staged
        ? v.settings.staged_recovery
          ? _('导入的智能优选尚未启用，请核对后点击“应用并检测”。')
          : _('导入的入口偏好尚未应用，请核对后单独保存。')
        : v.pending
          ? getStatus() && getStatus().state === 'disabled'
            ? _('设置已保存，等待主线路开启后由后台应用。')
            : _('设置已保存，等待后台处理本次请求…')
          : a.automatic && a.phase === 'restored'
            ? _('备用入口未通过验证，原入口设置已恢复，等待主线路重连。')
            : a.state === 'applied'
              ? _('入口设置已确认。') +
                (a.connected ? _(' 已完成连接检测；') : '') +
                (a.exit_verified ? _('原预期出口验证通过。') : _('请另行检测实际出口。'))
              : a.state === 'rejected'
                ? a.phase === 'cancelled'
                  ? a.settings_restored
                    ? _('切换已取消，原入口设置已恢复。连接状态请查看主线路。')
                    : a.disconnected
                      ? _('切换已取消，曾断开连接。请核对主线路状态。')
                      : _('入口操作已取消，请核对开关和线路状态。')
                  : _('应用前校验未通过；当前连接未改变，请核对能力和原出口基线。')
                : a.state === 'verifying'
                  ? _('正在连接并验证原出口…')
                  : a.state === 'rolling_back'
                    ? _('应用未通过，正在恢复并验证原入口…')
                    : a.state === 'unknown'
                      ? _('恢复结果未知，可能直连；请人工检查，不会继续自动切换。')
                      : a.state === 'failed'
                        ? _('入口应用失败；') +
                          (a.rollback_confirmed && v.override_observed &&
                           v.configured_override === a.previous
                            ? a.connected && a.exit_verified
                              ? _('原入口已重新连接，原出口验证通过。')
                              : _('已恢复原入口设置。')
                            : _('恢复未确认，请手动检查。'))
                        : a.state === 'applying'
                          ? _('入口事务正在处理或结果未确认；请读取状态，必要时人工核对。')
                          : _('保持现有入口。');
      // A historical proof is only about the address tested at that time.
      const wasRestored = a.settings_restored || (a.automatic && a.phase === 'restored');
      const provenAddress = wasRestored ? a.previous : a.state === 'applied' ? a.target : null;
      if (!v.pending && !v.settings.staged && typeof provenAddress === 'string' &&
          (!v.override_observed || v.configured_override !== provenAddress))
        message = _('当前入口与历史结果无法核对，请检查主线路。');
      if (endpointTracking) {
        if (v.settings.revision !== endpointTracking.revision) {
          message = _('本次请求已被另一个设置请求替代，请核对当前结果。');
          endpointTracking = null;
        } else if (
          a.revision === endpointTracking.revision &&
          ['applied', 'preserved', 'failed', 'rejected', 'unknown'].indexOf(a.state) >= 0
        )
          endpointTracking = null;
        else if (Date.now() - endpointTracking.started > 120000) {
          message = _('等待超过120秒，结果尚未确认；请读取当前状态，勿将保存成功当成已应用。');
          endpointTracking = null;
        }
      }
      var recovery = v.recovery_block || {};
      if (recovery.new_request_block) {
        var detail = recovery.reason || _('请读取当前状态，核对恢复结果。');
        if (recovery.terminal) {
          message =
            _('入口请求受阻，未保存或未应用：') +
            (recovery.code ? recovery.code + ' · ' : '') +
            detail;
          endpointTracking = null;
        } else message += ' · ' + _('入口请求受阻。') + ' ' + detail;
      }
      endpointSave.disabled = endpointBusy || !!recovery.new_request_block;
      if (v.warnings && v.warnings.length) message += ' · ' + v.warnings.join('；');
      if (v.warning && v.warning.message && v.pending) message += ' · ' + v.warning.message;
      if (
        recoveryTracking &&
        (!v.recovery_result || v.recovery_result.request_id !== recoveryTracking.id)
      )
        message += ' · ' + _('本次受控恢复已提交，等待后台验证结果');
      else if (v.recovery_result && v.recovery_result.message) {
        message +=
          ' · ' +
          _('上次受控恢复：') +
          when(v.recovery_result.time) +
          ' · ' +
          v.recovery_result.message;
        if (recoveryTracking && v.recovery_result.request_id === recoveryTracking.id)
          recoveryTracking = null;
      }
      endpointRecover.disabled = endpointBusy || !(v.recovery_offer && v.recovery_offer.available);
      endpointRecover.hidden = !recovery.startup_pause;
      if (unconfirmed && !recovery.new_request_block) message = uncertainMessage();
      if (endpointDirty || hoursDirty) message += ' · ' + _('表单中还有未提交的修改');
      endpointResult.textContent = message;
      renderQuality();
    }
    function hasBaseline() {
      return endpointLoaded && !!endpointBase.tag && Number.isInteger(endpointBase.hours);
    }
    function endpointAction(action, recoveryPayload) {
      if (
        endpointBusy ||
        (action === 'endpoint-save' &&
          endpointView &&
          endpointView.recovery_block &&
          endpointView.recovery_block.new_request_block)
      )
        return Promise.resolve();
      if (['endpoint-save', 'endpoint-schedule'].includes(action) && !hasBaseline()) {
        endpointResult.textContent = _('请先读取当前入口设置');
        return Promise.resolve();
      }
      if (action === 'endpoint-save' && (
        (endpointMode.value === 'candidate' &&
          (!endpointCandidates.value || endpointCandidates.selectedOptions?.[0]?.disabled)) ||
        (endpointMode.value === 'custom' && !endpointAddress.value.trim())
      )) {
        endpointResult.textContent = _('请先选择候选入口或填写 IPv4:端口');
        return Promise.resolve();
      }
      endpointBusy = true;
      endpointRead.disabled = true;
      endpointRefresh.disabled = true;
      endpointSave.disabled = true;
      endpointSchedule.disabled = true;
      endpointRecover.disabled = true;
      endpointResult.textContent =
        action === 'endpoint-save' ? _('正在提交，应用可能短暂重连…') : _('正在读取…');
      // Capture independently so a late response only acknowledges the submitted draft.
      const sentEdit = editVersion, sentHours = hoursVersion;
      let confirmed = false, sent = null;
      const schedule = { hours: Number(endpointHours.value), base_hours: endpointBase.hours };
      var entryRequest,
        auxMessage = null,
        entryPayload = {
          mode:
            endpointMode.value === 'preserve'
              ? 'preserve'
              : ['auto', 'smart'].includes(endpointMode.value)
                ? 'auto'
                : 'manual',
          address:
            endpointMode.value === 'candidate'
              ? endpointCandidates.value
              : endpointMode.value === 'custom'
                ? endpointAddress.value.trim()
                : '',
          base: endpointBase.tag,
          ...(schedule.hours === schedule.base_hours ? {} : schedule),
          recovery: endpointMode.value === 'smart'
        };
      return Promise.resolve()
        .then(function () {
          if (['endpoint-save', 'endpoint-schedule', 'endpoint-recover'].indexOf(action) >= 0) {
            entryRequest = boundRequest(
              action === 'endpoint-schedule'
                ? schedule
                : action === 'endpoint-recover'
                  ? recoveryPayload
                  : entryPayload
            );
            return fs.write(
              '/var/run/routepilot/' +
                (action === 'endpoint-schedule'
                  ? 'endpoint-schedule-input'
                  : action === 'endpoint-recover'
                    ? 'endpoint-recover-input'
                    : 'endpoint-input'),
              entryRequest.text,
              384
            );
          }
        })
        .then(function () {
          if (action === 'endpoint-save')
            sent = { id: entryRequest.id, payload: entryPayload, edit: sentEdit, hours: sentHours };
          return command(action, entryRequest && entryRequest.token);
        })
        .then(function (raw) {
          if (action === 'endpoint-info') return raw;
          if (entryRequest) {
            var saved = JSON.parse(raw);
            if (saved.request_id !== entryRequest.id || saved.saved !== true)
              throw Error(_('未收到本次入口请求确认'));
            if (sent && !acknowledgeEntry(sent, saved))
              throw Error(_('未收到本次入口请求确认'));
            confirmed = true;
            // Use confirmed preferences even when the following observation fails.
            if (sent || action === 'endpoint-schedule')
              endpointView = { ...endpointView, settings: saved.settings };
            if (action === 'endpoint-recover')
              recoveryTracking = { id: entryRequest.id, started: Date.now() };
            if (action === 'endpoint-schedule') {
              hoursDirty = sentHours !== hoursVersion;
              endpointBase.hours = saved.settings.hours;
              if (!hoursDirty) endpointHours.value = String(saved.settings.hours);
              auxMessage = saved.message;
            }
          }
          return command('endpoint-info');
        })
        .then(function (raw) {
          showEndpoint(JSON.parse(raw));
          if (auxMessage) endpointResult.textContent += ' · ' + auxMessage;
        })
        .catch(function (e) {
          // An earlier successful observation is no longer current after a failed read.
          if (endpointView) {
            endpointView = { ...endpointView, override_observed: false, configured_override: '' };
            endpointDetails.replaceChildren(E('p', {}, _('客户端配置的固定入口：') + _('暂不能确认')));
          }
          if (sent && !confirmed && !e.commandFailed) {
            unconfirmed = sent;
            endpointTracking = null;
          }
          const trackingSave = action === 'endpoint-info' && endpointTracking && !unconfirmed;
          const failed = confirmed || trackingSave
            ? action === 'endpoint-recover'
              ? _('恢复请求已提交，状态刷新失败，请重新读取结果')
              : _('设置已保存，状态刷新失败，请重新读取结果')
            : unconfirmed && (action === 'endpoint-info' || !e.commandFailed)
              ? uncertainMessage()
              : _('未完成：') + e.message;
          endpointResult.textContent = failed;
          if (action === 'endpoint-save')
            return command('endpoint-info')
              .then(function (raw) {
                showEndpoint(JSON.parse(raw));
                if (!confirmed && (!sent || e.commandFailed) && !endpointView.recovery_block?.new_request_block)
                  endpointResult.textContent = failed;
              })
              .catch(function () {
                endpointResult.textContent = failed;
              });
        })
        .finally(function () {
          endpointBusy = false;
          endpointRead.disabled = false;
          endpointRefresh.disabled = false;
          endpointSchedule.disabled = !hasBaseline();
          endpointRecover.disabled = !(
            endpointView &&
            endpointView.recovery_offer &&
            endpointView.recovery_offer.available
          );
          endpointSave.disabled = !hasBaseline() || !!(
            endpointView &&
            endpointView.recovery_block &&
            endpointView.recovery_block.new_request_block
          );
        });
    }
    function pollEndpoint() {
      if (endpointTracking && Date.now() - endpointTracking.started > 120000) {
        endpointTracking = null;
        endpointResult.textContent = _(
          '等待超过120秒，结果尚未确认；请读取当前状态，勿将保存成功当成已应用。'
        );
        return Promise.resolve();
      }
      if (recoveryTracking && Date.now() - recoveryTracking.started > 120000) {
        recoveryTracking = null;
        endpointResult.textContent = _('恢复请求等待超时，结果尚未确认；请读取当前状态。');
      }
      var refreshSmart =
        endpointView && endpointView.settings.recovery && Date.now() - lastRead >= 30000;
      if ((endpointTracking || recoveryTracking || refreshSmart) && !endpointBusy)
        return endpointAction('endpoint-info');
      return Promise.resolve();
    }
    var endpointRead = E(
      'button',
      {
        class: 'btn',
        click: function () {
          return endpointAction('endpoint-info');
        }
      },
      _('读取当前设置 / 应用结果')
    );
    var endpointRefresh = E(
      'button',
      {
        class: 'btn',
        click: function () {
          return endpointAction('endpoint-refresh');
        }
      },
      _('读取客户端最新本地候选（不切换）')
    );
    var endpointSave = E(
      'button',
      {
        class: 'btn cbi-button-action',
        click: function () {
          return endpointAction('endpoint-save');
        }
      },
      _('应用并检测（可能重连）')
    );
    var endpointSchedule = E(
      'button',
      {
        class: 'btn',
        click: function () {
          return endpointAction('endpoint-schedule');
        }
      },
      _('只保存同步间隔（不重连）')
    );
    endpointSave.disabled = endpointSchedule.disabled = true;
    var endpointRecover = E(
      'button',
      {
        class: 'btn',
        hidden: true,
        click: function () {
          var offer = endpointView && endpointView.recovery_offer;
          if (!offer || !offer.available) return;
          var confirm = E('input', { class: 'cbi-input-text', placeholder: 'RESTORE' });
          showImokModal(_('受控恢复原入口'), [
            E(
              'p',
              {},
              _(
                '仅恢复原事务入口并验证原出口，可能短暂直连。证据或验证不一致时仍保持阻断。总开关关闭时也会临时启动客户端验证，完成后仍保持关闭，不开启设备接管。请输入 RESTORE 确认。'
              )
            ),
            confirm,
            E(
              'button',
              {
                class: 'btn',
                click: function () {
                  if (confirm.value !== 'RESTORE') {
                    notify(_('请输入 RESTORE'), true);
                    return;
                  }
                  ui.hideModal();
                  return endpointAction('endpoint-recover', {
                    confirm: 'RESTORE',
                    revision: offer.revision,
                    context: offer.context
                  });
                }
              },
              _('确认恢复并验证')
            ),
            E(
              'button',
              {
                class: 'btn',
                click: function () {
                  ui.hideModal();
                }
              },
              _('取消')
            )
          ]);
        }
      },
      _('受控恢复原入口并验证')
    );
    var endpointQualityPending = 0;
    var endpointQualityStatus = E('p', { class: 'rp-help', role: 'status', 'aria-live': 'polite' });
    var endpointQualityRows = E('div', { class: 'rp-help' });
    var endpointQualityButton = E(
      'button',
      {
        class: 'btn',
        disabled: true,
        click: function () {
          endpointQualityPending = Date.now();
          endpointQualityButton.disabled = true;
          endpointQualityStatus.textContent = _('正在测量入口握手…');
          return command('endpoint-quality').catch(function (error) {
            endpointQualityPending = 0;
            endpointQualityButton.disabled = false;
            endpointQualityStatus.textContent = error.message;
          });
        }
      },
      _('测量已有候选')
    );
    var endpointQualityRendered = '';
    var lastManual = null;
    var lastStatus = null;
    function updateEndpointQuality(status, result) {
      lastStatus = status;
      lastManual = result;
      renderQuality();
    }
    function renderQuality() {
      const status = lastStatus;
      const result = lastManual;
      const now = Date.now();
      const running =
        feedback.fresh(status, now) &&
        status.state === 'running' &&
        !status.recovering &&
        status.backend === 'masque' &&
        status.protocol === 'MASQUE';
      const entries = (endpointView?.eligible || endpointView?.candidates?.entries || []).filter(
        (v) => !v.startsWith('[')
      );
      const automatic = endpointView?.automatic;
      // Older daemons did not bind measurements to a session. Never promote
      // those results, or a different candidate set, to current scores.
      const matches = (data, at) =>
        running &&
        status.runtime_id &&
        data.runtime_id === status.runtime_id &&
        data.endpoint_generation === (status.endpoint_generation || '') &&
        Number.isFinite(at) &&
        now / 1000 - at >= -5 &&
        now / 1000 - at < 1800 &&
        JSON.stringify(data.candidate_entries) === JSON.stringify(entries);
      const timedOut = endpointQualityPending && now - endpointQualityPending > 32000;
      if (
        timedOut ||
        (endpointQualityPending && result?.finished_at * 1000 >= endpointQualityPending - 500)
      )
        endpointQualityPending = 0;
      endpointQualityButton.disabled = !running || Boolean(endpointQualityPending);
      const manualOK = result?.state === 'done' && matches(result, result.finished_at);
      const autoOK =
        endpointView?.settings?.recovery &&
        ['ready', 'standby', 'unavailable'].includes(automatic?.state) &&
        automatic.revision === endpointView.settings.revision &&
        matches(automatic, automatic.checked_at);
      const useManual = manualOK && (!autoOK || result.finished_at >= automatic.checked_at);
      const active = useManual ? result : autoOK ? automatic : null;
      endpointCard.imokMeasurement = active;
      let message = '';
      if (
        endpointQualityPending ||
        (running && result?.state === 'running' && now / 1000 - result.started_at < 32)
      )
        message = _('正在测量入口握手…');
      else if (timedOut) message = _('入口测量超时，请重试。');
      else if (!running) message = _('入口测量需要运行中的 MASQUE 主线路。');
      else if (result?.state === 'error') message = _('入口测量未完成，请重试。');
      else if (result?.state === 'stale') message = _('线路或候选已变化，请重新测量。');
      if (!message && endpointView?.settings?.recovery) {
        message =
          {
            busy: _('已有测量任务，等待重试'),
            error: _('自动测量异常，等待重试'),
            measuring: _('正在测量备用入口'),
            deferred: _('等待恢复窗口'),
            empty: _('没有符合条件的入口'),
            changed: _('入口已被外部修改，暂停自动切换')
          }[automatic?.state] || '';
        if (!useManual && autoOK && automatic.state !== 'ready')
          message = _('本轮已测，暂无合格入口');
      }
      if (active) {
        const label = useManual ? _('手动测量') : _('自动测量');
        message = [message, label, when(useManual ? result.finished_at : automatic.checked_at)]
          .filter(Boolean)
          .join(' · ');
      } else if (!message && (result?.finished_at || automatic?.checked_at)) {
        message = _('测量记录已过期或与当前线路、候选不匹配，请重新测量。');
      }
      const key = JSON.stringify([message, result]);
      if (key === endpointQualityRendered && endpointQualityStatus.textContent === message) return;
      endpointQualityRendered = key;
      endpointQualityStatus.textContent = message;
      endpointQualityRows.replaceChildren();
      if (result?.state !== 'done') return;
      const summary = [
        result.transport === 'quic' ? _('QUIC 握手') : _('TCP/TLS 握手，当前 curl 不支持 HTTP/3'),
        when(result.finished_at)
      ].join(' · ');
      const list = E(
        'ul',
        {},
        (result.rows || []).map(function (row) {
          return E('li', {}, [
            row.address + ' · ' + (row.median_ms == null ? _('无有效握手') : row.median_ms + ' ms'),
            ' · ' + _('握手失败：') + row.failed + '/' + row.attempts,
            useManual && row.address === result.recommended ? ' · ' + _('推荐') : ''
          ]);
        })
      );
      endpointQualityRows.replaceChildren(
        useManual
          ? E('div', {}, [summary, list])
          : E('details', {}, [E('summary', {}, _('历史手动测量') + ' · ' + summary), list])
      );
    }
    var endpointCard = E('section', { class: 'rp-guide-step rp-endpoint-card' }, [
      E('h3', { class: 'rp-guide-heading' }, _('入口选择与候选同步')),

      E('label', { class: 'rp-cloud-field' }, [E('span', {}, _('入口方式')), endpointMode]),
      endpointModeHelp,
      endpointCandidateField,
      endpointCustomField,
      E('div', { class: 'rp-summary-actions imok-entry-apply' }, [endpointSave, endpointRecover]),
      endpointResult,
      E('h4', {}, _('自动同步')),
      E('label', { class: 'rp-cloud-field' }, [E('span', {}, _('候选同步间隔')), endpointHours]),
      E('div', { class: 'rp-summary-actions' }, [endpointSchedule]),
      E('h4', {}, _('读取与测量')),
      E('p', { class: 'rp-help' }, _('以下操作不切换入口，也不提交设置。')),
      E('div', { class: 'rp-summary-actions' }, [
        endpointRead,
        endpointRefresh,
        endpointQualityButton
      ]),
      endpointQualityStatus,
      endpointQualityRows
    ]);
    updateEndpointMode();
    return {
      snapshot: function () {
        return endpointView;
      },
      details: endpointDetails,
      card: endpointCard,
      poll: pollEndpoint,
      updateQuality: updateEndpointQuality,
      initialize: function () {
        if (!endpointLoaded && !endpointBusy) return endpointAction('endpoint-info');
      }
    };
  }
});
