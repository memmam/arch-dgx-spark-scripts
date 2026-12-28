"""Offline checks. These never change live interfaces, units or sysctls."""
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "argv", [name]):
        spec.loader.exec_module(module)
    return module


setup = load("spark-network-setup")
test_net = load("spark-net-test")


class NetworkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.etc = Path(tmp.name)

    def test_both_nodes(self):
        for host, suffix in (("spark-head", 1), ("spark-worker", 2)):
            files = setup.settings(host, self.etc)
            self.assertEqual(len(files), 5)
            for i, dev in enumerate(("rail0", "rail1")):
                prefix = self.etc / f"systemd/network/10-spark-cx7-{i}"
                link = files[prefix.with_suffix(".link")]
                network = files[prefix.with_suffix(".network")]
                self.assertIn(f"Property=ID_NET_NAME_PATH={dev}", link)
                self.assertIn("CombinedChannels=1", link)
                self.assertIn("Address=" + ("192.0.2.", "198.51.100.")[i] + f"{suffix}/24", network)
                self.assertIn("MTUBytes=9000", network)
                self.assertNotIn("Gateway=", network)
                self.assertIn(dev + ".arp_ignore = 1", files[self.etc / "sysctl.d/90-spark-cx7.conf"])
            with contextlib.redirect_stdout(io.StringIO()):
                for action in ("install", "install", "remove", "remove"):
                    setup.stage(files, action)
                    for path, content in files.items():
                        if action == "install":
                            self.assertEqual(path.read_bytes(), content.encode())
                        else:
                            self.assertFalse(path.exists())

    def test_refuse_other_host(self):
        with self.assertRaises(SystemExit):
            setup.settings("unknown", self.etc)

    def test_conflict_prevents_partial_write_and_removal(self):
        files = setup.settings("spark-head", self.etc)
        first, *_, last = files
        last.parent.mkdir(parents=True)
        last.write_bytes(b"existing")
        with self.assertRaises(SystemExit):
            setup.stage(files, "install")
        self.assertFalse(first.exists())
        first.parent.mkdir(parents=True)
        first.write_bytes(files[first].encode())
        with self.assertRaises(SystemExit):
            setup.stage(files, "remove")
        self.assertTrue(first.exists())
        self.assertEqual(last.read_bytes(), b"existing")

    def test_rdma_endpoints(self):
        rails = setup.PORTS
        links = dict(zip(rails, [("192.0.2.1", "192.0.2.2"), ("198.51.100.1", "198.51.100.2")]))
        ports = set()
        with patch.object(test_net, "links", links, create=True), patch.object(
                test_net, "host", side_effect=["remote0", "local0", "remote1", "local1"]):
            for i, dev in enumerate(rails):
                server, client = test_net.pair(dev, "ib_write_bw", ["--output=bandwidth"])
                for cmd, addr, hca in ((server, links[dev][1], f"remote{i}"),
                                       (client, links[dev][0], f"local{i}")):
                    self.assertIn("--bind_source_ip=" + addr, cmd)
                    self.assertEqual(cmd[cmd.index("-d") + 1], hca)
                self.assertEqual(client[-1], links[dev][1])
                self.assertEqual(server[server.index("-p") + 1], client[client.index("-p") + 1])
                ports.add(server[server.index("-p") + 1])
        self.assertEqual(len(ports), 2)


configure = load("configure")


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(head="first", worker="second", management="eno9",
                        rails=["cxzero", "cxone"], networks=["198.51.100.0/24", "203.0.113.0/24"],
                        host_ids=[7, 8], unbind=[])

    def test_custom_layout(self):
        for role in ["head", "worker"]:
            files = configure.render(self.cfg, role)
            self.assertEqual(set(files), {
                "spark-headless.service", "spark-boot-test.sh", "spark-reserves.sh", "spark-retest.sh",
                "spark-link.sh", "spark-net-test.py", "spark-network-setup.py",
            })
            self.assertIn("ConditionHost=" + self.cfg[role] + "\n", files["spark-headless.service"])
            self.assertIn('pci_list=""', files["spark-headless.service"])
            self.assertIn('== ' + self.cfg[role] + ' ', files["spark-boot-test.sh"])
            self.assertIn('head=(198.51.100.7 203.0.113.7)', files["spark-link.sh"])
            self.assertIn('worker=(198.51.100.8 203.0.113.8)', files["spark-link.sh"])
            self.assertIn('nic=(cxzero cxone)', files["spark-link.sh"])
            self.assertIn('"198.51.100.8"', files["spark-net-test.py"])
            self.assertIn('"eno9", "cxzero", "cxone"', files["spark-net-test.py"])
            self.assertIn('"second": ("198.51.100.8", "203.0.113.8")', files["spark-network-setup.py"])
            for content in files.values():
                self.assertNotIn("this-host", content)
                self.assertNotIn("192.0.2.", content)

    def test_optional_unbind(self):
        self.cfg["unbind"] = ["ffff:ff:1f.7"]
        unit = configure.render(self.cfg, "worker")["spark-headless.service"]
        self.assertIn('pci_list="ffff:ff:1f.7"', unit)

    def test_reject_unsafe_or_ambiguous_settings(self):
        for overrides in [dict(head="second"), dict(head="bad name"), dict(management="cxone"),
                          dict(rails=["lo", "rail"]), dict(host_ids=[7, 7]), dict(host_ids=[0, 8]),
                          dict(networks=["203.0.113.0/24", "203.0.113.0/24"]),
                          dict(unbind=["invalid"]), dict(head="bad%host"), dict(worker="a'b")]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                configure.render({**self.cfg, **overrides}, "worker")
