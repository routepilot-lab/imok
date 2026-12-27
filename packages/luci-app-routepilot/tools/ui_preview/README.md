# imOK 隔离预览

运行真实候选 view 和 feedback 模块，使用合成数据、原生DOM及轻量 LuCI 表单适配器。所有 fs/uci/RPC 在内存中模拟，不代理路由器接口；HTTP服务仅监听127.0.0.1，拒绝POST。覆盖 14 个页面。总览、客户端接入等流程提供模拟操作，其余页面可核对布局和字段，不能代替真实 LuCI 表单验收。

从项目根目录运行：

```sh
python3 -B packages/luci-app-routepilot/tools/ui_preview/server.py
```

访问 http://127.0.0.1:8767/cgi-bin/luci/admin/services/routepilot/overview 。场景选择器可查看连接、网站检测失败、关闭、等待应用、过期、空数据、异常连接、权限失败、读取中断、异常JSON和手动备用。开关只修改预览内存。

打开 http://127.0.0.1:8767/cgi-bin/luci/admin/services/routepilot/clients?demo=authorize 可模拟误贴网址和粘贴示例。请勿填入真实凭据。预览不会向 Cloudflare 发起登录或注册。

主题CSS需要预先放在 `.local/fixtures/argon-cascade.css`。本次已通过只读GET缓存实际Argon 2.2.9.4样式。缓存不入Git、不打包进插件，没有另行安装或分发字体。复现时应使用同一授权主题文件；服务不会自动访问生产设备取配置。

预览 `?baseline=1` 从 `pre-imok-ui-v2-20261108` Git标记读取原始view/CSS，使用同一适配器对照。切勿把该模拟预览当作线上安装版本。

启动服务后，可使用ego-browser执行：

```sh
ego-browser nodejs < packages/luci-app-routepilot/tools/ui_preview/browser-audit.mjs
ego-browser nodejs < packages/luci-app-routepilot/tools/ui_preview/interaction-audit.mjs
```

记录与截图写入忽略目录 `.local/ui-v2`。脚本使用同一专用TaskSpace，完成全部检查后由操作者结束测试空间。浏览器脚本中的等效视口/双倍根文字检查不等同于真实浏览器200%缩放；本次原生缩放尚未验证。

原有全量检查只在临时目录构建并自动清理测试IPK，不生成发行包：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 packages/luci-app-routepilot/tools/check_all.py \
  --luci-core .local/fixtures/luci.js \
  --report .local/ui-v2/checks-final/report.json
```

不要运行opkg安装、服务启停、生产开关、DNS清理、Cloudflare写操作或恢复流程来验证此预览。

`.local/fixtures/` 保存复测必需的既有 LuCI 核心与 Argon 样式输入，不能当历史测试缓存删除；新截图和检查结果仍写入各自的证据目录。

## 内嵌 V3 回归测试

从仓库根目录运行本地服务。正式页面从 LuCI 菜单引用的视图读取，测试服务只在本机提供合成数据。切换路由或刷新页面会重新装入样例。请勿输入真实凭据或上传真实备份。

```sh
python3 -B packages/luci-app-routepilot/tools/ui_preview/server.py --port 18767
```

访问 [V3 概览](http://127.0.0.1:18767/cgi-bin/luci/admin/services/routepilot/overview)。另开一个终端执行下列检查。将 PLAYWRIGHT_CORE 指向本机安装的 playwright-core 模块，CHROME 指向本机 Chrome 可执行文件。省略 LUCI_CORE 时使用预览器的 DOM 适配器。

```sh
LUCI_CORE="$PWD/.local/fixtures/luci.js" node packages/luci-app-routepilot/tools/ui_preview/v3-audit.cjs
```

脚本仅允许浏览器访问 127.0.0.1 的 18767 端口。提供匹配的本地核心文件时，脚本只提取类定义和 DOM 生成逻辑，不启动 LuCI 会话。表单、轮询、UCI 提交、后端命令及状态回执均由本机适配器提供。测试包含四种宽度、明暗外观、36 项索引、六张表单的提交路径、开关确认、失败回执、未保存编辑、设备和客户端。真实固件中的表单校验、权限、服务和外部网络仍需独立验收。

4.0.0-6 在同一脚本中增加了首装、下载失败重试、已备妥安装、未安装时离线与回滚、异常规则审核、三种 IPv6 策略和保存刷新、主线入口与智能优选草稿断言。预览参数包括 `runtime-missing`、`runtime-download-failed`、`runtime-ready`、`candidate`、`ipv6-direct`、`ipv6-proxy`、`smart` 和 `staged`。
