![imOK · 家里按设备分流，出门也能独立选出口](docs/images/imok-cover.png)

# imOK · Cloudflare 分流助手

**在 OpenWrt 路由器上，给家里的设备分别设置上网规则，给外出的手机单独选出口。** imOK 把 Cloudflare WARP、分流规则、独立客户端和网络诊断放在 LuCI 里。你可以让电视保持直连，让电脑按国内 IP 分流，手机离开家后仍用自己的连接。

[**下载 v6.3.1-1 正式版**](https://github.com/routepilot-lab/imok/releases/tag/v6.3.1-1) · [本版更新](docs/releases/v6.3.1-1.md) · [安装与升级](packages/luci-app-routepilot/INSTALL.zh-CN.md) · [手机接入](docs/CLIENT_ACCESS.md) · [常见问题](docs/FAQ.md) · [更新记录](CHANGELOG.md)

| 你的情况 | 下载 | 安装前请注意 |
| --- | --- | --- |
| 已有兼容的 imOK 运行环境 | [IPK 插件 · 583 KiB](https://github.com/routepilot-lab/imok/releases/download/v6.3.1-1/luci-app-routepilot_6.3.1-1_all.ipk) | 保留旧包并备份，直接升级，无需先卸载 |
| 首次安装或保留设置重装 | [完整安装套件](https://github.com/routepilot-lab/imok/releases/download/v6.3.1-1/imOK-6.3.1-1-install-kit.zip) | 解压后先读「开始阅读.md」，运行环境在线下载 |
| 想自己构建或核对文件 | [公开源码](https://github.com/routepilot-lab/imok/releases/download/v6.3.1-1/imOK-6.3.1-1-public-source.zip) · [SHA-256](https://github.com/routepilot-lab/imok/releases/download/v6.3.1-1/SHA256SUMS) | 安装包名沿用 luci-app-routepilot |

> 升级可能短暂断网。6.3.1 在高负载下仍有复查超时，Linux 默认接收缓冲下的密集 DNS 突发测试出现过丢包。请先阅读[已知限制](docs/KNOWN_LIMITS.md)，保留可回退的旧包和独立管理入口。

**使用前请准备**兼容的 OpenWrt 环境、自己的 Cloudflare Zero Trust 团队和所需的云端出口。项目不提供节点或带宽。安装说明以 GL-MT6000、ARM64、OpenWrt 24.10 为例，请先核对[运行环境](docs/WARP_RUNTIME.md)。

## 一眼看清流量从哪里出去

打开 **服务 → imOK 分流助手 → 概览**，沿着家庭设备、路由器、Cloudflare 和共享出口查看当前连接。网站检测单独显示，下面可以对照代理与直连流量。开启流量卸载时，观测值可能低于实际用量。

![V3 概览展示家庭设备、路由器、Cloudflare、出口和七天流量趋势](docs/images/imok-overview.png)

本页截图均来自 6.3.1 的 V3 页面，使用隔离演示数据。设备、流量、地址和延迟均为示例。

## 从你想做的事开始

| 想做什么 | 在 V3 里去哪里 | 可以怎么设置 |
| --- | --- | --- |
| 只有部分设备走代理 | 设备与分流 → 设备策略 | 选择设备、分流模式和断网保护，最多同时启用 8 条设备策略 |
| 全家按同一套规则上网 | 设备与分流 → 接管范围 | 选择局域网，设置国内 IP 直连、全部代理或名单分流 |
| 定时更新中国 IP 名单 | 设备与分流 → 网站规则 → 来源与频率 | 选择来源与更新周期，个人新增和排除独立保存 |
| 连接不稳时尝试其他入口 | 家庭线路 → 连接入口 | 打开「设置入口」，选择智能优选与故障切换，应用后核对结果 |
| 出门后用手机单独连接 | 独立客户端 → 新增客户端 | 注册 MASQUE 或 WireGuard 身份，为这台设备选择已有出口 |
| 路由器显示已连接，网页却打不开 | 网络诊断 → 网站与 DNS | 分开核对直连、代理网站和解析结果，再到事件记录查看原因 |
| 安装组件或迁移设置 | 系统维护 | 查看安装与更新、备份迁移及运行保护 |

### 家里的设备，各用各的规则

按设备分流时，电脑和电视可以使用不同的规则。经过路由器代理的流量共用家庭出口。要让手机走另一个出口，请为它创建独立客户端。

![设备策略列表展示按设备分流、断网保护与累计流量](docs/images/imok-device-traffic.png)

<details>
<summary><b>查看中国 IP、国内域名、代理域名和直连域名的更新设置</b></summary>

自动更新保留个人覆盖。迁移前请另外备份个人规则，常规设置导出不包含全部规则和身份。

![网站规则的来源与频率页面](docs/images/imok-rules.png)

</details>

### 换入口时，保留原来的出口

**入口**决定如何接入 Cloudflare，**出口**决定网站看到哪个公网地址。智能优选默认关闭。开启后，imOK 会比较候选的成功率、延迟和波动。主线持续异常且满足切换条件时，才会尝试其他入口，随后核对原出口。换入口不会替你切换地区。

![智能优选已配置时的候选同步、故障切换及 QUIC 探测结果](docs/images/imok-endpoint.png)

<details>
<summary><b>查看网站检测与 DNS 诊断</b></summary>

单个网站返回 403 时，系统会检查另一站。DNS 局部异常与隧道故障分别判断。检测来自路由器，终端上的 Wi-Fi 和应用还需单独核对。

![网络诊断中的网站与 DNS 检测](docs/images/imok-diagnostics.png)

</details>

<details>
<summary><b>查看 Workers 手动备用线路</b></summary>

Workers 备用仅支持 IPv4 TCP，需要手动启用。智能入口切换只在 WARP 主线路内尝试其他入口。[部署指南](docs/WORKERS_SETUP.md)

![Workers 备用线路的授权、入口、检测和启用流程](docs/images/imok-workers.png)

</details>

### 手机离开家，也能独立选出口

例如，家中电脑沿用家庭出口，出差手机使用另一个已部署的出口。每个客户端单独注册、导出和撤销。路由器最多管理 32 条独立客户端记录，实际注册数量取决于团队权限和配额。

![我的客户端列表展示协议、注册状态、独立出口和配置交付](docs/images/imok-clients.png)

<details>
<summary><b>查看新建客户端与协议选择</b></summary>

![新建独立客户端并选择 WireGuard](docs/images/imok-client-protocol.png)

MASQUE 支持直接导入、扫码或私密订阅。WireGuard 支持扫码、下载或复制配置。请保护配置、二维码和订阅地址。[完整接入步骤](docs/CLIENT_ACCESS.md)

</details>

## 6.3.1 的网络恢复改进

- 宽带默认路由恢复时，唤醒新的连通性检查。路由变化本身不会触发切线。
- IPv6 核验放到后台，等待探测机会时不会记成网络故障。IPv4 可以继续独立核验。
- 巡检、入口优选和最终核验共享探测上限。保留最后确认机会，减少持续故障时反复重建。
- 对比测速识别跨秒停顿，过短或中断的样本不参与稳定速度排名。

**还有哪些限制？** 在 172 组没有额外恢复信号的本地模拟中，3 秒内发起复查的场景从 6.3 的 94 组增加到 154 组，仍有 18 组超时。这里测的是发起检查的时间，终端重新上网还需要后续验证。真实断网、设备吞吐与负载、升级回退和连续 72 小时运行仍待独立实机验收。[验证说明](docs/releases/v6.3.1-1.md) · [已知限制](docs/KNOWN_LIMITS.md)

## 安装与升级

1. **新设备**下载所选版本的 `install-kit.zip`，解压后先读「开始阅读.md」。首装程序会在线准备依赖，WARP 组件需另行下载。
2. **已装 imOK** 先保留旧 IPK，单独备份设置、覆盖规则和私有身份。已有兼容运行环境时只升级同一发行版的 `.ipk`，无需先卸载或重新注册。升级可能短暂断网，请预留独立管理入口。
3. **已卸载但保留了设置** 先看[保留设置重装说明](docs/INSTALL_KIT.md)，不要把重装程序用于普通升级。

安装后核对插件与后台版本、入口、出口、接管范围和实际联网情况。设备断网保护未开启时，撤回接管后流量可能使用宽带直连。需要保护的设备请先阅读[断网保护与 IPv6 限制](docs/KNOWN_LIMITS.md)。

## 开发与反馈

我用 Codex 和 Claude 一起开发 imOK。项目采用原生 LuCI JavaScript、Python 和 UCI。当前正式版为 **v6.3.1-1**。[历史版本](https://github.com/routepilot-lab/imok/releases)可用于核对旧版功能和升级记录。

```sh
python3 packages/luci-app-routepilot/tools/asset_versions.py --check
python3 packages/luci-app-routepilot/tools/build.py
python3 packages/luci-app-routepilot/tools/check_all.py --luci-core /path/to/target/luci.js --report .local/check-all/report.json
```

[提交问题](https://github.com/routepilot-lab/imok/issues/new/choose) 时请附版本、机型、复现步骤和脱敏错误。请勿上传完整配置、登录链接、私钥、二维码或订阅地址。

[许可证](LICENSE) · [第三方说明](THIRD_PARTY_NOTICES.txt) · [实机验收清单](docs/HARDWARE_ACCEPTANCE.md) · [所有发行版](https://github.com/routepilot-lab/imok/releases)

## English overview

imOK is a LuCI app for OpenWrt that manages Cloudflare WARP, LAN and per-device routing, independent MASQUE and WireGuard clients, DNS diagnostics and endpoint recovery. Bring your own Cloudflare Zero Trust team and egress routes. **v6.3.1-1 is the current stable plugin release.** Screenshots use synthetic data. Review the [known limits](docs/KNOWN_LIMITS.md) for high-load recovery delays, Linux UDP burst loss and pending hardware tests.
