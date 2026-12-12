# Synthetic unit-test addresses; no live router, tenant or user configuration.
import copy
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import runpy
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "root/usr/lib/routepilot"))
import exits
import warp_cli
import control
import masque_config
import mplane

IDS = [
    "11111111-1111-4111-8111-111111111111",
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333",
    "abcdefab-abcd-4abc-8abc-abcdefabcdef",
]


def directory(ids=IDS):
    return (
        "Currently selected: "
        + IDS[0]
        + "\n\nVirtual Networks:\n"
        + "".join(
            "\n  ID: %s\n  Name: %s\n  Comment: note\n  Default: %s\n"
            % (ident, "同名网络" if i < 2 else "任意地区 " + str(i), "true" if i == 3 else "false")
            for i, ident in enumerate(ids)
        )
    )


class ExitTests(unittest.TestCase):
    def test_all_networks_are_returned_without_region_name_matching(self):
        items = exits.parse_networks(directory())
        self.assertEqual([n["id"] for n in items], IDS)
        self.assertEqual(items[0]["name"], items[1]["name"])
        self.assertTrue(items[-1]["is_default"])
        self.assertFalse(any("Comment" in n for n in items))
        self.assertEqual(exits.parse_networks(directory([])), [])
        self.assertEqual(exits.parse_networks(directory([IDS[-1].upper()]))[0]["id"], IDS[-1])

    def test_bad_partial_duplicate_or_oversize_directory_fails_as_a_whole(self):
        bad = [
            directory().replace(IDS[1], "bad"),
            directory().replace("Default: false", "Default: unknown", 1),
            directory([IDS[0], IDS[0]]),
            directory() + "\n-- more --",
            directory().replace("Virtual Networks:", "Other:"),
            directory().rsplit("Default:", 1)[0],
            directory().replace("Name:", "Label:", 1),
            "x" * 1048577,
        ]
        for raw in bad:
            with self.subTest(raw=raw[:40]), self.assertRaises(ValueError):
                exits.parse_networks(raw)
        with patch.object(warp_cli, "MAX_NETWORKS", 2), self.assertRaises(ValueError):
            exits.parse_networks(directory())

    def test_legacy_and_arbitrary_uuid_resolve_without_mutating_config(self):
        for key in ["default", "seoul", "usa"]:
            main = {"exit": key, "vnet_" + key: IDS[-1].upper()}
            before = copy.deepcopy(main)
            self.assertEqual(masque_config.resolve_exit(main), IDS[-1])
            self.assertEqual(main, before)
        self.assertEqual(masque_config.resolve_exit({"vnet_seoul": IDS[-1]}), IDS[-1])
        self.assertEqual(masque_config.resolve_exit({"exit": IDS[-1].upper()}), IDS[-1])
        for main in [
            {"exit": ""},
            {"exit": "default"},
            {"exit": "bad"},
            {"exit": "usa", "vnet_usa": "broken"},
        ]:
            with self.assertRaises(ValueError):
                masque_config.resolve_exit(main)

    def test_uuid_compiles_with_same_policy_as_legacy_mapping(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "china.txt").write_text("1.0.1.0/24\n")
            cfg = {
                "main": {"exit": "usa", "vnet_usa": IDS[-1]},
                "policies": [
                    {
                        "id": "one",
                        "enabled": "1",
                        "ip": "10.77.50.100",
                        "mac": "02:00:00:00:00:01",
                        "mode": "global",
                    }
                ],
            }
            old = masque_config.compile_config(cfg, Path(folder))
            cfg["main"]["exit"] = IDS[-1]
            new = masque_config.compile_config(cfg, Path(folder))
            self.assertEqual(old["vnet"], new["vnet"])
            self.assertEqual(old["nft"], new["nft"])

    def test_read_action_has_no_uci_or_selection_side_effect(self):
        child = Mock(returncode=0)
        child.communicate.return_value = (directory(), "")
        with (
            patch.object(exits.subprocess, "Popen", return_value=child) as popen,
            patch.object(control, "command") as command,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            control.control("discover")
            self.assertEqual(len(json.loads(out.getvalue())["networks"]), 4)
            command.assert_not_called()
        args = popen.call_args.args[0]
        self.assertEqual(args[-2:], ["vnet", "--no-paginate"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(popen.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_timeout_kills_query_process_group_and_reports_no_partial_result(self):
        children = [Mock(pid=1234 + i, returncode=-9) for i in range(2)]
        for child in children:
            child.communicate.side_effect = [subprocess.TimeoutExpired("cli", 8), ("partial", "")]
        with (
            patch.object(exits.subprocess, "Popen", side_effect=children),
            patch.object(exits.os, "killpg") as kill,
        ):
            with self.assertRaises(RuntimeError):
                exits.read_networks()
            self.assertEqual(kill.call_args_list, [unittest.mock.call(1234,signal.SIGKILL),unittest.mock.call(1235,signal.SIGKILL)])
        for child in children:
            self.assertEqual(child.communicate.call_count, 2)
            self.assertTrue(all(0 < call.kwargs.get("timeout",0) <= 8 for call in child.communicate.call_args_list))

    def test_first_timeout_retries_once_and_recovers_complete_directory(self):
        slow = Mock(pid=1234,returncode=-9)
        slow.communicate.side_effect = [subprocess.TimeoutExpired("cli",8),("partial secret", "secret")]
        good = Mock(returncode=0)
        good.communicate.return_value = (directory(),"")
        with patch.object(exits.subprocess,"Popen",side_effect=[slow,good]) as popen, patch.object(exits.os,"killpg"):
            value = exits.read_networks()
        self.assertTrue(value["available"])
        self.assertEqual(value["attempts"],2)
        self.assertEqual(len(value["networks"]),4)
        self.assertEqual(popen.call_count,2)
        for call in popen.call_args_list:
            self.assertEqual(call.args[0][-2:],["vnet","--no-paginate"])

    def test_real_query_process_is_killed_before_retry_without_router_commands(self):
        original_popen = subprocess.Popen
        processes = []
        def launch(args, **kwargs):
            self.assertEqual(args[-2:],["vnet","--no-paginate"])
            code = "import time;print('partial',flush=True);time.sleep(60)" if not processes else "print("+repr(directory())+")"
            process = original_popen([sys.executable,"-c",code],**kwargs)
            processes.append(process)
            return process
        with patch.object(exits.subprocess,"Popen",side_effect=launch),patch.object(exits,"ATTEMPT_SECONDS",0.4),patch.object(exits,"REAP_SECONDS",0.1),patch.object(exits,"TOTAL_SECONDS",1.5):
            value = exits.read_networks()
        self.assertEqual(value["attempts"],2)
        self.assertEqual(len(value["networks"]),4)
        self.assertEqual(processes[0].returncode,-signal.SIGKILL)
        self.assertEqual(processes[1].returncode,0)

    def test_transient_failure_retries_but_permanent_failure_and_format_do_not(self):
        temporary = Mock(returncode=1)
        temporary.communicate.return_value = ("", "Error communicating with daemon: temporarily unavailable")
        good = Mock(returncode=0)
        good.communicate.return_value = (directory(),"")
        with patch.object(exits.subprocess,"Popen",side_effect=[temporary,good]):
            self.assertEqual(exits.read_networks()["attempts"],2)
        for output,code in (("not a directory",0),("Not registered",1)):
            bad = Mock(returncode=code)
            bad.communicate.return_value = (output, "sensitive upstream body")
            with patch.object(exits.subprocess,"Popen",return_value=bad) as popen:
                with self.assertRaises(exits.DirectoryError) as caught:
                    exits.read_networks()
            self.assertEqual(caught.exception.code,"format_changed" if code==0 else "client_unavailable")
            popen.assert_called_once()
            self.assertNotIn("sensitive",str(caught.exception))

    def test_attempt_and_retry_share_bounded_time_including_reap(self):
        clock = [100.0]
        children = [Mock(pid=1234+i,returncode=-9) for i in range(2)]
        for child in children:
            def communicate(*,timeout):
                clock[0] += timeout
                if timeout > 1:
                    raise subprocess.TimeoutExpired("cli",timeout)
                return ("partial","")
            child.communicate.side_effect = communicate
        with patch.object(exits.time,"monotonic",side_effect=lambda:clock[0]), patch.object(exits.subprocess,"Popen",side_effect=children),patch.object(exits.os,"killpg"):
            with self.assertRaises(exits.DirectoryError) as caught:
                exits.read_networks()
        self.assertEqual(caught.exception.code,"timeout")
        self.assertLessEqual(clock[0]-100,17)

    def test_reap_never_communicates_without_timeout_or_starts_overlapping_retry(self):
        child = Mock(pid=1234,returncode=None)
        child.poll.return_value = None
        child.communicate.side_effect = subprocess.TimeoutExpired("cli",8)
        with patch.object(exits.subprocess,"Popen",return_value=child) as popen,patch.object(exits.os,"killpg"):
            with self.assertRaises(exits.DirectoryError):
                exits.read_networks()
        popen.assert_called_once()
        self.assertTrue(all(0 < call.kwargs.get("timeout",0) <= 8 for call in child.communicate.call_args_list))
        child.stdout.close.assert_called_once()
        child.stderr.close.assert_called_once()

    def test_wrapper_preserves_safe_failure_receipt_and_empty_success(self):
        wrapper=ROOT/"root/usr/libexec/routepilot-exits"
        error=exits.DirectoryError("timeout",attempts=2)
        with patch.object(exits,"read_networks",side_effect=error),patch.object(sys,"argv",["routepilot-exits"]),patch("sys.stdout",new_callable=io.StringIO) as out:
            runpy.run_path(str(wrapper),run_name="__main__")
        value=json.loads(out.getvalue())
        self.assertEqual((value["available"],value["networks"],value["error_code"],value["attempts"]),(False,[],"timeout",2))
        self.assertIn("超时",value["message"])
        with patch.object(exits,"read_networks",side_effect=RuntimeError("token=secret")),patch.object(sys,"argv",["routepilot-exits"]),patch("sys.stdout",new_callable=io.StringIO) as out:
            runpy.run_path(str(wrapper),run_name="__main__")
        self.assertNotIn("secret",out.getvalue())
        self.assertFalse(json.loads(out.getvalue())["available"])
        child=Mock(returncode=0)
        child.communicate.return_value=(directory([]),"")
        with patch.object(exits.subprocess,"Popen",return_value=child):
            self.assertTrue(exits.read_networks()["available"])

    def test_bad_wrapper_arguments_stay_nonzero_and_never_query(self):
        with patch.object(exits,"read_networks") as read,patch.object(sys,"argv",["routepilot-exits","token=secret"]):
            with self.assertRaises(SystemExit) as caught:
                runpy.run_path(str(ROOT/"root/usr/libexec/routepilot-exits"),run_name="__main__")
        self.assertNotIn("secret",str(caught.exception))
        read.assert_not_called()

    def test_missing_uuid_does_not_issue_switch_or_connect(self):
        with patch.object(mplane, "cli", return_value=Mock(stdout=directory())) as cli:
            with self.assertRaises(ValueError):
                mplane.Plane().connect("55555555-5555-4555-8555-555555555555")
        self.assertEqual(cli.call_count, 1)
        self.assertEqual(cli.call_args.args, ("vnet", "--no-paginate"))

    def test_read_acl_is_separate_from_mutating_executable_and_top_tabs_include_runtime_installation(
        self,
    ):
        acl = json.loads((ROOT / "root/usr/share/rpcd/acl.d/luci-app-routepilot.json").read_text())[
            "luci-app-routepilot"
        ]
        self.assertEqual(acl["read"]["file"]["/usr/libexec/routepilot-exits"], ["exec"])
        self.assertNotIn("/usr/libexec/routepilot", acl["read"]["file"])
        self.assertNotIn("uci", acl["read"]["ubus"])
        self.assertEqual(acl["write"]["ubus"]["uci"], ["commit"])
        self.assertEqual(acl["write"]["uci"], ["routepilot"])
        menu = json.loads(
            (ROOT / "root/usr/share/luci/menu.d/luci-app-routepilot.json").read_text()
        )
        children = [k.rsplit("/", 1)[1] for k in menu if k.count("/") == 3]
        self.assertEqual(
            set(children),
            {
                "overview",
                "basic",
                "devices",
                "dns",
                "rules",
                "advanced",
                "diagnostics",
                "backup",
                "workers",
                "cloudflare",
                "clients",
                "runtime",
            },
        )
