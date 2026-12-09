import tarfile
import tempfile
import unittest
from pathlib import Path

from devstudio.adapter.generate import _flash_from_sdk, _wifi_from_sdk
from devstudio.tools.knowledge.peripherals import current_release_id


class AgentsReleaseTests(unittest.TestCase):
    def test_support_list_follows_agents_not_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "devstudio.yaml").write_text(
                "release_id: AnyCloud39AV200_V1.04\nproject:\n  name: anypi_nova\n",
                encoding="utf-8",
            )
            (project / "AGENTS.md").write_text(
                "<!-- devstudio:begin -->\n"
                "- Chip/芯片: Sky39AV130  SDK: V1.03  release_id: Sky39AV130_V1.03\n"
                "<!-- devstudio:end -->\n",
                encoding="utf-8",
            )
            error, release = current_release_id(project)
            self.assertEqual(error, "")
            self.assertEqual(release, "Sky39AV130_V1.03")

    def test_yaml_fallback_when_agents_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "devstudio.yaml").write_text(
                "release_id: AnyCloud39AV200_V1.04\n",
                encoding="utf-8",
            )
            error, release = current_release_id(project)
            self.assertEqual(error, "")
            self.assertEqual(release, "AnyCloud39AV200_V1.04")


class SdkArchiveScanTests(unittest.TestCase):
    def test_flash_and_wifi_from_unextracted_sdk(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp)
            (sdk / "os").mkdir()
            uboot = sdk / "os" / "uboot.tar.gz"
            with tarfile.open(uboot, "w:gz") as handle:
                ids = sdk / "spi-nor-ids.c"
                ids.write_text('{ INFO("gd25q128", 0, 0, 0, 0, 0) },\n', encoding="utf-8")
                nand = sdk / "nand_ids.c"
                nand.write_text('LEGACY_ID_NAND("NAND 1MiB", 0, 1, 0, 0),\n', encoding="utf-8")
                handle.add(ids, arcname="uboot/drivers/mtd/spi/spi-nor-ids.c")
                handle.add(nand, arcname="uboot/drivers/mtd/nand/raw/nand_ids.c")
                ids.unlink()
                nand.unlink()
            isa = sdk / "os" / "driver_isa" / "arm"
            isa.mkdir(parents=True)
            (isa / "libdrv_wifi_ak6018_sdio.a").write_bytes(b"")
            (isa / "libdrv_wifi_rtl8188ftv_lib.a").write_bytes(b"")
            flash = _flash_from_sdk(sdk, "Sky39AV130_V1.03")
            wifi = _wifi_from_sdk(sdk, "Sky39AV130_V1.03")
            self.assertEqual([row["model"] for row in flash["spi_nor"]], ["gd25q128"])
            self.assertEqual(flash["raw_nand"]["count"], 1)
            self.assertEqual(wifi["rows"][0]["model"], "ak6018_sdio")
            self.assertEqual(wifi["rows"][0]["bus"], "SDIO")
            self.assertEqual(len(wifi["rows"]), 1)


if __name__ == "__main__":
    unittest.main()
