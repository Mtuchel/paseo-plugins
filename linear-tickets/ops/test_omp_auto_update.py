#!/usr/bin/env python3
"""Tests for omp-auto-update (TUC-3654): python3 -m unittest ops/test_omp_auto_update.py

Stdlib only. Every run gets a temp HOME, a stub bin directory as the whole PATH
(OMP_AUTO_UPDATE_PATH) and stub host commands, so no real `omp update`, broker, SSH or
launchd/systemd service is reachable.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "omp-auto-update")

# Real utilities the script itself needs; everything else is a stub below.
COREUTILS = ("cat", "chmod", "cp", "date", "grep", "head", "ls", "mkdir", "mv", "rm", "sed",
             "sleep", "tail", "tee", "tr", "python3")

STUBS = {
    "omp": r"""#!/bin/bash
printf 'omp %s\n' "$*" >>"$STUB_LOG"
case "$1" in
  --version) printf 'omp/%s\n' "$(cat "$HOME/.local/bin/omp")" ;;
  update)
    if [ "${2:-}" = --check ]; then
      if [ "$(cat "$HOME/.local/bin/omp")" = "$(cat "$HOME/omp-target")" ]; then
        echo "omp is up to date"; exit 0
      fi
      echo "New version available: $(cat "$HOME/omp-target")"; exit 0
    fi
    [ -e "$HOME/break-rollback" ] && rm -f "$HOME/.paseo/omp-update/backups"/*/omp
    cat "$HOME/omp-target" >"$HOME/.local/bin/omp"; exit 0 ;;
  -p)
    if [[ "$*" == *" --model deepseek/deepseek-flash "* ]]; then
      echo "402 Insufficient Balance"; exit 1
    fi
    echo ok
    if [ -e "$HOME/model-failed" ]; then exit 1; fi ;;
  auth-broker) exit 0 ;;
esac
exit 0
""",
    "node": r"""#!/bin/bash
printf 'node %s\n' "$*" >>"$STUB_LOG"
line=$(head -n1 "$HOME/gate-exits" 2>/dev/null || true)
if [ -n "$line" ]; then sed -i '1d' "$HOME/gate-exits"; else line=0; fi
echo "planning smoke: exit $line"
exit "$line"
""",
    "curl": r"""#!/bin/bash
printf 'curl %s\n' "$*" >>"$STUB_LOG"
case "$*" in
  */v1/healthz) printf '{"version": "%s"}\n' "$(cat "$HOME/broker-version" 2>/dev/null || cat "$HOME/.local/bin/omp")" ;;
  */v1/usage) printf '{"reports": [{"provider": "anthropic"}, {"provider": "openai-codex"}]}\n' ;;
  *) exit 1 ;;
esac
""",
    "systemctl": r"""#!/bin/bash
printf 'systemctl %s\n' "$*" >>"$STUB_LOG"
if [ "$1 $2" = "--user is-enabled" ]; then
  [ -e "$HOME/broker-enabled" ] && exit 0
  exit 1
fi
exit 0
""",
    "sqlite3": r"""#!/bin/bash
printf 'sqlite3 %s\n' "$*" >>"$STUB_LOG"
dest=${2#.backup \'}; dest=${dest%\'}
printf 'db\n' >"$dest"
""",
    "ssh": r"""#!/bin/bash
printf 'ssh %s\n' "$*" >>"$STUB_LOG"
exit 1
""",
    "osascript": r"""#!/bin/bash
printf 'notify %s\n' "$*" >>"$STUB_LOG"
exit 0
""",
}


class Harness:
    def __init__(self, role, gate_exits=(), broker_enabled=True, node=True):
        self.root = tempfile.mkdtemp(prefix="omp-auto-update-test-")
        self.home = os.path.join(self.root, "home")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        os.makedirs(os.path.join(self.home, ".paseo"))
        os.makedirs(os.path.join(self.home, ".omp", "agent"))
        os.makedirs(os.path.join(self.home, ".local", "bin"))
        self.write_home(os.path.join(".omp", "agent", "config.yml"), "model: deepseek/deepseek-flash\n")
        self.write_home(os.path.join(".omp", "agent", "agent.db"), "db\n")
        self.write_home(os.path.join(".omp", "auth-broker.token"), "token\n")
        self.write_home("omp-target", "19.4.0\n")
        self.write_home("gate-exits", "".join("%s\n" % code for code in gate_exits))
        self.write_home(os.path.join(".local", "bin", "omp"), "19.3.0\n")
        if broker_enabled:
            self.write_home("broker-enabled", "")
        if role != "server":
            # Clients update only once the broker host already runs the target.
            self.write_home("broker-version", "19.4.0\n")
        plugins = os.path.join(self.root, "plugins", "linear-tickets", "scripts")
        os.makedirs(plugins)
        with open(os.path.join(plugins, "planning-smoke.mjs"), "w") as f:
            f.write("// stub\n")
        self.stub_log = os.path.join(self.root, "stub.log")
        for name, body in STUBS.items():
            if name != "node" or node:
                self.write_stub(name, body)
        for name in COREUTILS:
            real = shutil.which(name)
            if real:
                os.symlink(real, os.path.join(self.bin, name))
        self.role = role

    def write_home(self, name, content):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def write_stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, 0o755)

    def run(self, *args, script=SCRIPT, override=True):
        env = {
            "HOME": self.home,
            "PATH": os.environ["PATH"],
            "STUB_LOG": self.stub_log,
            "OMP_AUTO_UPDATE_ROLE": self.role,
            "OMP_AUTO_UPDATE_PATH": self.bin,
            "OMP_BROKER": "http://127.0.0.1:9",
            "PASEO_PLUGINS_DIR": os.path.join(self.root, "plugins"),
            "TMPDIR": os.path.join(self.root, "tmp"),
        }
        if not override:
            del env["PASEO_PLUGINS_DIR"]
        os.makedirs(env["TMPDIR"], exist_ok=True)
        node = os.path.join(self.bin, "node")
        if os.path.exists(node):
            env["OMP_AUTO_UPDATE_NODE"] = node
        return subprocess.run(["/bin/bash", script, *args], env=env, cwd=self.root,
                              capture_output=True, text=True, timeout=120)

    def status(self):
        try:
            with open(os.path.join(self.home, ".paseo", "omp-update", "status.json")) as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def binary(self):
        with open(os.path.join(self.home, ".local", "bin", "omp")) as f:
            return f.read().strip()

    def calls(self):
        try:
            with open(self.stub_log) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def node_runs(self):
        return self.calls().count("node ")

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


class GateTest(unittest.TestCase):
    def make(self, **kwargs):
        harness = Harness(**kwargs)
        self.addCleanup(harness.cleanup)
        return harness

    def test_prepaid_provider_exhaustion_does_not_block_flash_smoke(self):
        harness = self.make(role="server")
        result = harness.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(harness.status()["result"], "updated")
        self.assertEqual(harness.calls().count("omp -p "), 2)

    def test_failed_model_command_even_with_ok_rolls_back_before_restart(self):
        harness = self.make(role="server")
        harness.write_home("model-failed", "")
        result = harness.run()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(harness.binary(), "19.3.0")
        self.assertNotIn("systemctl --user restart", harness.calls())
        self.assertIn("model smoke test failed", harness.status()["message"])

    # AC-2: a passing baseline and a failing post-update check roll back.

    def test_client_rolls_back_on_each_nonzero_exit(self):
        for code in (1, 2, 137):
            with self.subTest(code=code):
                harness = self.make(role="client", gate_exits=(0, code, 0))
                result = harness.run()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(harness.binary(), "19.3.0")
                status = harness.status()
                self.assertEqual(status["result"], "failed")
                self.assertIn("planning smoke check failed on 19.4.0: exit %d" % code,
                              status["message"])
                self.assertNotIn("restored check failed", status["message"])
                self.assertEqual(harness.node_runs(), 3)

    def test_broker_host_rolls_back_before_broker_restart(self):
        harness = self.make(role="server", gate_exits=(0, 1, 0))
        result = harness.run()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(harness.binary(), "19.3.0")
        self.assertNotIn("systemctl --user restart", harness.calls())
        self.assertEqual(harness.status()["result"], "failed")

    def test_restored_check_failure_keeps_primary_reason(self):
        harness = self.make(role="client", gate_exits=(0, 1, 1))
        result = harness.run()
        self.assertEqual(result.returncode, 1, result.stderr)
        message = harness.status()["message"]
        self.assertIn("planning smoke check failed on 19.4.0: exit 1", message)
        self.assertIn("restored check failed: exit 1", message)

    def test_rollback_failure_keeps_the_existing_message(self):
        harness = self.make(role="client", gate_exits=(0, 1, 0))
        harness.write_home("break-rollback", "")
        result = harness.run()
        self.assertEqual(result.returncode, 1, result.stderr)
        message = harness.status()["message"]
        self.assertIn("ROLLBACK FAILED", message)
        self.assertNotIn("restored check failed", message)
        self.assertEqual(harness.node_runs(), 2)

    # AC-3: no freeze when the baseline already fails or the check cannot run.

    def test_pass_then_pass_updates(self):
        harness = self.make(role="client", gate_exits=(0, 0))
        result = harness.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(harness.binary(), "19.4.0")
        status = harness.status()
        self.assertEqual(status["result"], "updated")
        self.assertIn("planning gate: before pass (exit 0: planning smoke: exit 0), after pass",
                      status["message"])

    def test_failed_baseline_still_updates(self):
        for exits in ((1, 1), (1, 0)):
            with self.subTest(exits=exits):
                harness = self.make(role="client", gate_exits=exits)
                result = harness.run()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(harness.binary(), "19.4.0")
                status = harness.status()
                self.assertEqual(status["result"], "updated")
                self.assertIn("planning gate: before fail", status["message"])

    def test_unknown_baseline_still_updates(self):
        for exits in ((2, 0), (3, 0)):
            with self.subTest(exits=exits):
                harness = self.make(role="client", gate_exits=exits)
                result = harness.run()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(harness.status()["result"], "updated")
                self.assertIn("planning gate: before unknown", harness.status()["message"])

    def test_mac_uses_local_node_before_an_unconfigured_mise_shim(self):
        harness = self.make(role="mac", gate_exits=(0,), node=False)
        for name, body in ((".local/bin/node", STUBS["node"]),
                           (".local/share/mise/shims/node", "#!/bin/bash\nexit 1\n")):
            harness.write_home(name, body)
            os.chmod(os.path.join(harness.home, name), 0o755)
        result = harness.run("--gate-check")
        self.assertTrue(result.stdout.startswith("pass:"), result.stdout)
        self.assertEqual(harness.node_runs(), 1)

    def test_missing_node_is_an_unknown_baseline(self):
        harness = self.make(role="client", gate_exits=(0, 0), node=False)
        result = harness.run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(harness.status()["result"], "updated")
        self.assertIn("planning gate: before unknown (cannot run: no node)",
                      harness.status()["message"])

    # AC-4: failure status and notification.

    def test_failure_writes_failed_status_and_target(self):
        harness = self.make(role="client", gate_exits=(0, 1, 0))
        harness.run()
        status = harness.status()
        self.assertEqual(status["result"], "failed")
        self.assertEqual(status["target"], "19.4.0")
        self.assertEqual(status["from"], "19.3.0")

    def test_mac_notifies_and_keeps_the_binary(self):
        harness = self.make(role="mac", gate_exits=(0, 1))
        result = harness.run()
        self.assertEqual(result.returncode, 1, result.stderr)
        status = harness.status()
        self.assertEqual(status["result"], "failed")
        self.assertIn("previous keg kept", status["message"])
        self.assertIn("notify", harness.calls())
        self.assertEqual(harness.node_runs(), 2)

    # --gate-check: proves the gate runs, without updating anything.

    def test_gate_check_reports_and_does_not_update(self):
        harness = self.make(role="client", gate_exits=(0,))
        result = harness.run("--gate-check")
        self.assertEqual(result.returncode, 0, result.stderr)
        line = result.stdout.strip().splitlines()[-1]
        self.assertTrue(line.startswith("pass: exit 0:"), line)
        self.assertIn("omp " + os.path.join(harness.bin, "omp"), line)
        self.assertIn("node " + os.path.join(harness.bin, "node"), line)
        self.assertIn("script " + os.path.join(harness.root, "plugins", "linear-tickets",
                                              "scripts", "planning-smoke.mjs"), line)
        self.assertNotIn("omp update", harness.calls())
        self.assertIsNone(harness.status())

    def test_linked_updater_uses_its_own_probe_unless_overridden(self):
        harness = self.make(role="mac", gate_exits=(0, 0))
        release = os.path.join(harness.root, "pinned release", "linear-tickets")
        os.makedirs(os.path.join(release, "ops"))
        target = shutil.copy(SCRIPT, os.path.join(release, "ops"))
        os.makedirs(os.path.join(release, "scripts"))
        probe = os.path.join(release, "scripts", "planning-smoke.mjs")
        with open(probe, "w") as f:
            f.write("// pinned release\n")
        link = os.path.join(harness.home, ".paseo", "omp-auto-update")
        os.symlink(os.path.relpath(target, os.path.dirname(link)), link)
        default = harness.run("--gate-check", script=link, override=False)
        self.assertTrue(default.stdout.startswith("pass:"), default.stderr)
        self.assertIn("script " + probe, default.stdout)
        custom = harness.run("--gate-check", script=link)
        self.assertIn("script " + os.path.join(harness.root, "plugins", "linear-tickets",
                                              "scripts", "planning-smoke.mjs"), custom.stdout)
        self.assertNotIn("omp update", harness.calls())

    def test_gate_check_reports_fail_and_unknown(self):
        harness = self.make(role="client", gate_exits=(1,))
        self.assertTrue(harness.run("--gate-check").stdout.startswith("fail:"))
        broken = self.make(role="client", node=False)
        out = broken.run("--gate-check").stdout
        self.assertTrue(out.startswith("unknown: cannot run: no node"), out)

    def test_gate_check_passes_the_omp_on_path(self):
        harness = self.make(role="mac", gate_exits=(0,))
        harness.run("--gate-check")
        self.assertIn("--omp " + os.path.join(harness.bin, "omp"), harness.calls())


if __name__ == "__main__":
    unittest.main()
