#!/usr/bin/env python3
"""Check the Kind-only guard and release/image wiring without a cluster."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("redeploy-nico-pilot.sh")
REVISION = "0123456789abcdef0123456789abcdef01234567"


class RedeployNicoPilotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        self.calls.touch()
        kubeconfig = self.root / "kind.kubeconfig"
        kubeconfig.touch()

        stubs = {
            "git": f"""#!/bin/sh
echo "git $*" >> "$CALLS"
case "$*" in
  *'branch --show-current'*) echo osac-7351-nico-fnn-pilot ;;
  *'rev-parse HEAD'*) echo {REVISION} ;;
esac
""",
            "kubectl": """#!/bin/sh
echo "kubectl $*" >> "$CALLS"
if [ "$1" = config ]; then echo "$FAKE_CONTEXT"; exit 0; fi
""",
            "helm": """#!/bin/sh
echo "helm $*" >> "$CALLS"
case "$*" in
  *' list '*) echo "$FAKE_RELEASES" ;;
  *'get values'*) echo "$FAKE_VALUES" ;;
esac
""",
            "make": "#!/bin/sh\necho \"make $*\" >> \"$CALLS\"\n",
            "docker": "#!/bin/sh\necho \"docker $*\" >> \"$CALLS\"\n",
        }
        for name, content in stubs.items():
            path = self.bin / name
            path.write_text(content)
            path.chmod(0o755)

        pilot_dir = self.root / ".local/share/nico-pilot"
        pilot_dir.mkdir(parents=True)
        for name in ("ca-bundle.crt", "ncx-service-secret.txt"):
            (pilot_dir / name).write_text("fixture")
        # Preserve the real Bash and Python interpreters for the installer and
        # CIDR validation. Record the two cluster-facing configuration steps.
        (self.bin / "bash").write_text("""#!/bin/sh
case "$1" in *seed-nico-bmi-pilot.sh) echo seed >> "$CALLS" ;; *) exec /bin/bash "$@" ;; esac
""")
        (self.bin / "python3").write_text("""#!/bin/sh
case "$1" in *configure-nico-fnn-pilot.py) echo credentials >> "$CALLS" ;; *) exec /usr/bin/python3 "$@" ;; esac
""")
        for name in ("bash", "python3"):
            (self.bin / name).chmod(0o755)

        self.env = os.environ.copy()
        self.env.update(
            PATH=f"{self.bin}:{self.env['PATH']}",
            CALLS=str(self.calls),
            HOME=str(self.root),
            KUBECONFIG=str(kubeconfig),
            NS="osac",
            KIND_CLUSTER_NAME="osac-dev",
            NICO_PILOT_GITHUB_REPO="vladikr/osac",
            NICO_PILOT_BRANCH="osac-7351-nico-fnn-pilot",
            NICO_PILOT_CONTAINER_TOOL="docker",
            FAKE_CONTEXT="kind-osac-dev",
            FAKE_RELEASES="[]",
        )

    def run_script(self):
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def calls_text(self):
        return self.calls.read_text()

    def test_fresh_install_enables_controllers_after_credentials(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls_text().splitlines()
        stages = [i for i, line in enumerate(calls) if "install-osac " in line]
        self.assertEqual(len(stages), 2)
        stage, activate = stages
        self.assertIn("operator.controllers.networking=false", calls[stage])
        self.assertIn("--set bmf.replicaCount=0", calls[stage])
        self.assertIn("kind-instance-nico-fabric.yaml", calls[activate])
        self.assertIn("-f values/dev/kind-instance-nico-pilot.yaml --set bmf.replicaCount=1", calls[activate])
        self.assertIn("virtualNetworkIPv4CIDR=10.182.0.0/24", calls[activate])
        self.assertIn("subnetIPv4CIDR=10.182.0.0/24", calls[activate])
        self.assertNotIn("awx.project.", calls[activate])
        self.assertLess(stage, next(i for i, line in enumerate(calls) if "install-devstack " in line))
        self.assertLess(calls.index("seed"), calls.index("credentials"))
        self.assertLess(calls.index("credentials"), activate)
        self.assertIn("rollout restart deployment bmf-operator-controller-manager", calls[-2])

    def test_builds_and_loads_every_changed_image(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls_text()
        self.assertIn("fulfillment-service:0123456789ab", calls)
        self.assertIn("osac-operator:0123456789ab", calls)
        self.assertIn("execution-environment-build IMG=ghcr.io/osac-project/osac-aap:0123456789ab", calls)
        self.assertIn("image-build IMG=ghcr.io/osac-project/bare-metal-fulfillment-operator:0123456789ab", calls)
        self.assertIn("awx.project.controllerVarsUrl=https://raw.githubusercontent.com/vladikr/osac/" + REVISION, calls)
        self.assertIn("service.images.service.tag=0123456789ab", calls)
        self.assertIn("operator.image.tag=0123456789ab", calls)
        self.assertIn("bmf.image.tag=0123456789ab", calls)

    def test_upgrade_keeps_the_original_default_network(self):
        self.env["FAKE_RELEASES"] = '[{"status": "deployed"}]'
        self.env["FAKE_VALUES"] = (
            '{"global": {"networking": {"fabricManager": "nico",'
            ' "networkClass": {"defaults": {"subnetIPv4CIDR": "10.182.0.0/24"}}}}}')
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls_text().count("install-osac "), 1)

        self.env["NICO_PILOT_DEFAULT_CIDR"] = "10.182.1.0/24"
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("original default CIDR", result.stderr)

    def test_default_network_must_be_inside_the_tenant_supernet(self):
        for cidr in ("10.181.0.32/28", "10.182.0.0/16", "10.182.0.0/29", "10.182.0.1/24", "nonsense"):
            with self.subTest(cidr=cidr):
                self.env["NICO_PILOT_DEFAULT_CIDR"] = cidr
                result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("inside 10.182.0.0/16", result.stderr)
                self.assertNotIn("git -C", self.calls_text())

    def test_wrong_cluster_stops_before_fetch_or_deploy(self):
        self.env["FAKE_CONTEXT"] = "nico-hub"
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected kind-osac-dev", result.stderr)
        self.assertNotIn("git -C", self.calls_text())
        self.assertNotIn("make -C", self.calls_text())

    def test_missing_nico_credential_files_stop_before_fetch(self):
        (self.root / ".local/share/nico-pilot/ca-bundle.crt").unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing NICo pilot credential files", result.stderr)
        self.assertNotIn("git -C", self.calls_text())


if __name__ == "__main__":
    unittest.main()
