include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-routepilot
PKG_VERSION:=4.0.0
PKG_RELEASE:=1
PKG_LICENSE:=MIT GPL-2.0
PKG_MAINTAINER:=imok contributors

include $(INCLUDE_DIR)/package.mk

define Package/luci-app-routepilot
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=imOK MASQUE per-device routing
  PKGARCH:=all
  DEPENDS:=+luci-base +python3-light +python3-urllib +python3-logging +python3-ctypes +python3-openssl +python3-uuid +python3-codecs +openssl-util +ip-full +nftables-json +kmod-tun +kmod-veth +conntrack +curl +ca-bundle
endef

define Package/luci-app-routepilot/conffiles
/etc/config/routepilot
endef

define Build/Compile
	python3 ./tools/asset_versions.py --check
endef

define Package/luci-app-routepilot/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] && exit 0
chmod 600 /etc/config/routepilot
rm -f /tmp/luci-indexcache /tmp/luci-indexcache.*.json
/etc/init.d/rpcd reload
/etc/init.d/routepilot-egress-guard enable || exit 1
/etc/init.d/routepilot-egress-guard start || exit 1
/etc/init.d/routepilot enable || exit 1
/etc/init.d/routepilot start || exit 1
exit 0
endef

define Package/luci-app-routepilot/prerm
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] && exit 0
fail() {
	echo "imOK: $$1" >&2
	echo "imOK: 已中止，现有网络接管与保护规则保持由 imOK 管理。请在 LuCI 关闭 imOK 或重启路由器后重试。" >&2
	if [ "$$ACTION" = remove ]; then
		echo "imOK: 仍无法卸载时，可执行 opkg remove --force-remove luci-app-routepilot，然后立即重启路由器以清除内存中的接管规则。" >&2
	fi
	exit 1
}
ACTION="$$1"
/etc/init.d/routepilot stop
/usr/libexec/routepilot cleanup || fail "未能确认已撤回网络接管"
/etc/init.d/routepilot disable
if [ "$$ACTION" = remove ]; then
	/usr/bin/python3 -B /usr/lib/routepilot/egress_guard.py remove || fail "未能移除设备断网保护"
	/etc/init.d/routepilot-egress-guard disable || fail "未能停用设备断网保护的开机启动"
fi
exit 0
endef

define Package/luci-app-routepilot/install
	$(CP) ./root/* $(1)/
	printf '{"product": "%s", "package": "%s-%s"}\n' '$(PKG_VERSION)' '$(PKG_VERSION)' '$(PKG_RELEASE)' > $(1)/usr/share/routepilot/version.json
	$(RM) -r $(1)/usr/lib/routepilot/__pycache__
	$(INSTALL_DIR) $(1)/www
	$(CP) ./htdocs/* $(1)/www/
	chmod 600 $(1)/etc/config/routepilot
	chmod 755 $(1)/etc/init.d/routepilot $(1)/etc/init.d/routepilot-egress-guard $(1)/usr/libexec/routepilot $(1)/usr/libexec/routepilot-exits $(1)/usr/libexec/routepilot-observe $(1)/usr/libexec/routepilot-traffic $(1)/usr/libexec/routepilot-backup-list $(1)/usr/libexec/routepilot-clients $(1)/usr/libexec/routepilot-clients-list $(1)/usr/libexec/routepilot-device-usage $(1)/usr/libexec/routepilot-runtime $(1)/usr/libexec/routepilot-runtime-status $(1)/usr/libexec/routepilot-runtime-first-install $(1)/usr/libexec/routepilot-ipv6-preflight $(1)/usr/libexec/routepilot-ipv6-discover
endef

$(eval $(call BuildPackage,luci-app-routepilot))
