"""Versioned non-credential settings migration; imported entries remain staged."""

import json
import hashlib
from settings_schema import ENUMS, LISTS, validate_row
from pathlib import Path
import re
import tempfile
import shlex
from runtime import RUN, atomic, command
from egress_guard import boot_config, scope
from ipv6_plane import proxy_selectors
from public_errors import ControlError
import endpoint_control as endpoint
import config_gate

INPUT = RUN / "settings-import-input"
UCI = Path("/etc/config/routepilot")


# Explicit per-section migration schema. Never treat all UCI options as portable.
# The preview applies the same schema before writing a request (tested for parity).
MAIN_FIELDS = frozenset(
    """enabled preparing organization backend scope exit warp_protocol warp_memory_recovery warp_daily_rebuild
lan_interface lan_interfaces lan_network lan_mode bypass_clients ipv6_mode ipv6_proxy_exits
dns_domestic dns_foreign dns_transport dns_cache warp_dns_mode warp_dns_pinned warp_dns_custom
update_hours china_url china_domains_url gfw_url whitelist_url
custom_direct_domains custom_proxy_domains custom_direct_ips custom_proxy_ips
vnet_default vnet_seoul vnet_usa expected_default expected_seoul expected_usa""".split()
)
POLICY_FIELDS = frozenset("enabled name ip mac mode egress_guard ipv6_mode".split())


def portable(kind, key):
    if kind == "policy":
        return key in POLICY_FIELDS
    return kind == "main" and (
        key in MAIN_FIELDS or bool(re.fullmatch(r"expected_[a-f0-9]{32}", key))
    )


def normalize_settings(row):
    if row[".type"] == "main":
        # Request IDs belong to the source supervisor, including in older v2/v3 files.
        row.pop("update_nonce", None)
        row.pop("apply_nonce", None)
        row.pop("egress_guard", None)
    elif row.get("egress_guard") == "inherit":
        row["egress_guard"] = "0"


def validate(document):
    if not isinstance(document, dict) or document.get("format") not in (
        "routepilot-masque-v2",
        "routepilot-masque-v3",
    ):
        raise ControlError("备份格式无效")
    allowed = {"format", "sections"} | (
        {"endpoint"} if document["format"] == "routepilot-masque-v3" else set()
    )
    if set(document) - allowed:
        raise ControlError("备份包含未知字段")
    rows = document.get("sections")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 64:
        raise ControlError("备份配置节无效")
    names = set()
    main = 0
    clean = []
    for row in rows:
        if not isinstance(row, dict) or len(row) > 128:
            raise ControlError("备份配置节无效")
        name = row.get(".name", "")
        kind = row.get(".type", "")
        if (
            not isinstance(name, str)
            or not re.fullmatch("[A-Za-z0-9_]{1,32}", name)
            or name in names
            or kind not in ("main", "policy")
        ):
            raise ControlError("备份配置节无效")
        names.add(name)
        if kind == "main":
            if name != "main":
                raise ControlError("总配置名称无效")
            main += 1
        item = {".name": name, ".type": kind}
        for key, value in row.items():
            if key.startswith("."):
                continue
            if not re.fullmatch("[a-z_][a-z0-9_]{0,63}", key):
                raise ControlError("备份字段无效")
            values = value if isinstance(value, list) else [value]
            limit = (
                2000
                if key
                in (
                    "custom_direct_domains",
                    "custom_proxy_domains",
                    "custom_direct_ips",
                    "custom_proxy_ips",
                )
                else 256
            )
            if len(values) > limit or not all(
                isinstance(x, str)
                and len(x) <= 2048
                and not any(ord(c) < 32 or ord(c) == 127 for c in x)
                for x in values
            ):
                raise ControlError("备份字段值无效")
            if portable(kind, key):
                item[key] = value
        validate_row(kind, item)
        item["enabled"] = "0"
        if kind == "main":
            from warp_bootstrap_dns import preferences

            preferences(item)
            item.update(preparing="0", backend="masque")
        normalize_settings(item)
        clean.append(item)
    if main != 1:
        raise ControlError("备份缺少总配置")
    # Old backups reset entry preference to preserve, never inherit a target machine's pending request.
    preferences = (
        document.get("endpoint", {}) if document["format"] == "routepilot-masque-v3" else {}
    )
    if not isinstance(preferences, dict) or set(preferences) - {
        "mode",
        "address",
        "hours",
        "recovery",
    }:
        raise ControlError("入口备份字段无效")
    cfg = endpoint.validate(preferences)
    cfg.update(revision="", staged=True, staged_recovery=cfg["recovery"], recovery=False)
    return clean, cfg


def export():
    with endpoint.locked():
        cfg = endpoint.settings()
        values = json.loads(
            command(["ubus", "call", "uci", "get", '{"config":"routepilot"}']).stdout
        )["values"]
        rows = []
        for name, value in values.items():
            row = dict(value)
            row[".name"] = name
            if row.get(".type") in ("main", "policy"):
                normalize_settings(row)
                rows.append(
                    {
                        k: v
                        for k, v in row.items()
                        if k in (".name", ".type") or portable(row[".type"], k)
                    }
                )
        document = dict(
            format="routepilot-masque-v3",
            sections=rows,
            endpoint={
                **{k: cfg[k] for k in ("mode", "address", "hours")},
                "recovery": cfg.get("staged_recovery", False) or cfg.get("recovery", False),
            },
        )
        validate(document)
        # Match the existing UTF-8 file limit, including the CLI's final newline.
        if len(json.dumps(document, ensure_ascii=False).encode()) + 1 > 262144:
            raise ControlError(
                "配置备份超过当前 256 KiB 导入上限，未生成无法恢复的文件；现有设置未改动"
            )
        return document


def quote(value):
    return "'" + value.replace("'", "'\\''") + "'"


def render(rows):
    lines = []
    for row in rows:
        lines.append("config " + row[".type"] + " " + quote(row[".name"]))
        for key, value in row.items():
            if key.startswith("."):
                continue
            if isinstance(value, list):
                lines.extend(" list " + key + " " + quote(x) for x in value)
            else:
                lines.append(" option " + key + " " + quote(value))
    return "\n".join(lines) + "\n"


def verify_sections(content, expected):
    """Read the staged UCI serialization independently; no shell evaluation."""
    actual = []
    try:
        for line in content.splitlines():
            tokens = shlex.split(line, comments=True)
            if not tokens:
                continue
            op, key, val = tokens
            if op == "config":
                actual.append({".type": key, ".name": val})
            elif op == "option" and key not in actual[-1]:
                actual[-1][key] = val
            elif op == "list" and isinstance(actual[-1].get(key, []), list):
                actual[-1].setdefault(key, []).append(val)
            else:
                raise ValueError()
        # Empty lists have no representation in UCI. Retain list order, scalar
        # types, policy order, IDs and every nonempty portable option.
        if actual != [{k: v for k, v in row.items() if v != []} for row in expected]:
            raise ValueError()
    except (IndexError, ValueError):
        raise ControlError("导入配置与预览不一致，请检查缺失或变化的字段") from None


def staged_content(rows, *, timeout=30):
    # No real config is touched until the target UCI parser accepts the whole document.
    with tempfile.TemporaryDirectory(prefix="routepilot-import-", dir=RUN) as folder:
        directory = Path(folder)
        (directory / "delta").mkdir()
        command(
            ["uci", "-c", folder, "-t", str(directory / "delta"), "import", "routepilot"],
            data=render(rows), timeout=timeout,
        )
        command(["uci", "-c", folder, "-t", str(directory / "delta"), "commit", "routepilot"], timeout=timeout)
        content = (directory / "routepilot").read_text()
        verify_sections(content, rows)
    return content


def snapshot(path):
    if path.is_symlink():
        raise ControlError("配置路径无效")
    return path.read_text() if path.exists() else None


def import_settings(request_id):
    from worker_backend import guard

    with guard(), endpoint.locked(), config_gate.writer():
        from request_input import read_request

        recover_pending()
        doc = read_request(INPUT, request_id, 264192)
        rev = doc.pop("base_revision", None) if isinstance(doc, dict) else None
        if rev is not None and rev != revision():
            raise ControlError("配置已变化，请重新预览后再导入")
        rows, preferences = validate(doc)
        endpoint.reject_new_requests()
        current = boot_config()
        if (RUN / "ipv6-guard-owner.json").exists() or (
            current["main"].get("enabled") == "1" and (scope(current) or proxy_selectors(current))
        ):
            raise ControlError(
                "当前断网保护尚未撤回，导入会替换接管范围；请先关闭接管并确认清理完成"
            )
        content = staged_content(rows)
        if UCI.is_symlink():
            raise ControlError("配置路径无效")
        before = UCI.read_text()
        if rev is not None and rev != revision():
            raise ControlError("配置已变化，请重新预览后再导入")
        target_config, target_marker = endpoint.preference_documents(preferences)
        pending = journal()
        original = [before, snapshot(endpoint.CONFIG), snapshot(endpoint.intent_path())]
        target = [
            content,
            json.dumps(target_config),
            json.dumps(target_marker) if target_marker else None,
        ]
        endpoint.durable(pending, dict(version=2, original=original, target=target))
        try:
            # Stage first: a crash cannot accidentally apply a migrated endpoint to a live line.
            endpoint.store_preferences(preferences)

            def verify_current():
                # This is after staging and fsync, immediately before replace.
                # An external writer may ignore the plugin's cooperative lock.
                current = snapshot(UCI)
                if current != before:
                    if current is not None:
                        # Only preferences belong to this migration so far.
                        # Retain the newer UCI in both sides of crash recovery.
                        original[0] = target[0] = current
                        endpoint.durable(pending, dict(version=2, original=original, target=target))
                    raise ControlError("配置已变化，请重新预览后再导入")
                if [snapshot(p) for p in migration_files()[1:]] != target[1:]:
                    raise ControlError("入口设置已变化，请重新预览后再导入")

            config_gate.invalidate_views(endpoint.RUN)
            atomic(UCI, content, 0o600, verify_current)
            command(["uci", "revert", "routepilot"])
            endpoint.sync_directory(UCI.parent)
            verify_sections(UCI.read_text(), rows)
            if [
                snapshot(p) for p in migration_files()
            ] != target or endpoint.settings() != preferences:
                raise ControlError("导入后核对未通过")
            endpoint.remove_durable(pending)
        except Exception:
            recover_pending()
            raise
        return dict(
            imported=True,
            request_id=request_id.split(":")[0],
            enabled=False,
            endpoint_staged=True,
            message="配置已导入，分流与断网保护均待手动启用；入口偏好待核对后单独保存应用，身份与历史事务未迁移",
        )


def journal():
    return endpoint.CONFIG.with_name("migration-pending.json")


def migration_files():
    return UCI, endpoint.CONFIG, endpoint.intent_path()


def recover_pending():
    """Called with endpoint lock held. Never restore over a later unrelated change."""
    path = journal()
    if not path.exists():
        return False
    if path.is_symlink() or UCI.is_symlink():
        raise ControlError("请核对未完成的迁移记录")
    data = json.loads(path.read_text())
    files = migration_files()
    current = [snapshot(p) for p in files]
    if data.get("version") == 2:
        old, target = data["original"], data["target"]
    elif data.get("version") == 1:
        # A 5.0 journal lacks target endpoint values. Never assume an
        # independently changed preference is safe to overwrite.
        old = [
            data["config"],
            data["endpoint"],
            json.dumps(data["intent"]) if data["intent"] is not None else None,
        ]
        target = [data["target"], None, None]
    else:
        raise ControlError("无法识别迁移版本，请人工核对")
    if not all(
        isinstance(group, list)
        and len(group) == 3
        and isinstance(group[0], str)
        and all(v is None or isinstance(v, str) for v in group)
        for group in (old, target)
    ) or any(v not in (x, y) for v, x, y in zip(current, old, target)):
        raise ControlError("迁移期间配置发生变化，已保留后续改动及恢复记录，请人工核对")
    # Validate all files before restoring any one of them. A crash during
    # recovery leaves only original/target states and can be retried safely.
    for index in (2, 1, 0):
        item = files[index]
        if snapshot(item) != current[index]:
            raise ControlError("恢复期间配置发生变化，请人工核对")
        if old[index] is None:
            item.unlink(missing_ok=True)
        elif current[index] != old[index]:
            atomic(item, old[index])
        endpoint.sync_directory(item.parent)
    if [snapshot(p) for p in files] != old:
        raise ControlError("恢复读回未确认，请人工核对")
    endpoint.remove_durable(path)
    return True


def recover_before_start():
    if journal().exists():
        with endpoint.locked(), config_gate.writer():
            recover_pending()


def revision():
    files = (UCI, endpoint.CONFIG, endpoint.intent_path())
    digest = hashlib.sha256()
    for path in files:
        if path.is_symlink():
            raise ControlError("配置路径无效")
        data = path.read_bytes() if path.exists() else None
        digest.update(b"missing" if data is None else hashlib.sha256(data).digest())
    return digest.hexdigest()


def check_draft(request_id):
    from request_input import claim_request

    with claim_request(RUN / "rules-input", request_id, 270336) as draft:
        if not isinstance(draft, dict) or draft.get("kind") not in ("main", "policy"):
            raise ControlError("请核对设置类型")
        row = draft.get("values")
        if not isinstance(row, dict) or any(not portable(draft["kind"], k) for k in row):
            raise ControlError("请核对设置字段")
        try:
            validate_row(draft["kind"], row)
        except ValueError as error:
            raise ControlError("设置未保存，请核对设备地址、接口及分流选项") from error
    return dict(valid=True, request_id=request_id.split(":")[0])


def schema():
    from rules_overrides import load, revision as rules_revision

    try:
        personal = rules_revision(load())
    except (ValueError, OSError):
        personal = None
    return dict(enums=ENUMS, lists=LISTS, base_revision=revision(), personal_revision=personal)


def personal_export():
    from rules_overrides import load, revision as rules_revision

    rules = load()
    result = dict(format="routepilot-personal-v1", rules=rules, revision=rules_revision(rules))
    if len(json.dumps(result, ensure_ascii=False).encode()) >= 262144:
        raise ControlError("个人规则超过 256 KiB，请先精简；未截断导出")
    return result


def personal_import(request_id):
    from rules_catalog import operation_lock
    from rules_overrides import load, normalize, revision as rules_revision, save, KINDS
    from runtime import RULES
    from request_input import read_request
    from worker_backend import guard

    doc = read_request(INPUT, request_id, 264192)
    if (
        not isinstance(doc, dict)
        or doc.get("format") != "routepilot-personal-v1"
        or (doc.get("strategy") not in ("merge", "replace"))
    ):
        raise ControlError("个人规则文件或导入方式无效")
    rules = normalize(doc.get("rules"))
    if rules_revision(rules) != doc.get("revision"):
        raise ControlError("个人规则文件已变化，请重新导出")
    with guard(), operation_lock(RULES):
        if boot_config()["main"].get("enabled") == "1":
            raise ControlError("请先停止接管，再导入个人规则")
        before = load(RULES)
        if doc.get("base_revision") != rules_revision(before):
            raise ControlError("个人规则已变化，请重新预览")
        if doc["strategy"] == "merge":
            for kind in KINDS:
                for field in ("added", "excluded"):
                    rules[kind][field] = sorted(set(before[kind][field]) | set(rules[kind][field]))
        rules = normalize(rules)
        try:
            save(RULES, rules)
            if load(RULES) != rules:
                raise ControlError("规则读回失败")
        except Exception:
            save(RULES, before)
            raise
    return dict(imported=True, request_id=request_id.split(":")[0])
