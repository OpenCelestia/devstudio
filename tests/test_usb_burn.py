import tempfile
import unittest
from pathlib import Path

from devstudio.tools.device.cmd import run_device


def _product(root: Path, os_name: str, with_romfs: bool) -> None:
    product = root / "project" / "mira"
    product.mkdir(parents=True)
    (product / "config.mk").write_text(
        "CONFIG_OS_NAME = " + os_name + "\n"
        "CONFIG_SOC_PLATFORM = Sky39AV130\n"
        "CONFIG_SOC_SDK_VERSION = V1.03\n"
        "CONFIG_BOARD = EVB\n",
        encoding="utf-8",
    )
    burn = root / "out" / "mira" / "burntool"
    burn.mkdir(parents=True)
    (burn / "burn.ini").write_text("[Config]\nFile Name=board.txt\n", encoding="utf-8")
    (burn / "board.txt").write_text(
        "download_to_nand1 = u-boot-spl.bin, SPL, 0x0, 0x1000\n"
        "download_to_nand2 = root.romfs, ROOTFS, 0x1000, 0x2000\n"
        "download_to_nand3 = uImage, KERNEL, 0x3000, 0x4000\n"
        "download_to_nand4 = config.lfs, CONFIG, 0x5000, 0x1000\n",
        encoding="utf-8",
    )
    (burn / "u-boot-spl.bin").write_bytes(b"spl")
    (burn / "uImage").write_bytes(b"kernel")
    (burn / "config.lfs").write_bytes(b"cfg")
    if with_romfs:
        (burn / "root.romfs").write_bytes(b"romfs")


class UsbBurnPlanTest(unittest.TestCase):
    def test_app_plans_rootfs_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _product(root, "aos", True)
            code = run_device(["burn", "--product", "mira", "--kind", "app"], root)
            self.assertEqual(code, 0)

    def test_part_requires_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _product(root, "aos", True)
            code = run_device(["burn", "--product", "mira", "--kind", "part"], root)
            self.assertEqual(code, 1)

    def test_linux_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _product(root, "linux", True)
            code = run_device(["burn", "--product", "mira", "--kind", "app"], root)
            self.assertEqual(code, 1)

    def test_full_needs_every_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _product(root, "aos", False)
            code = run_device(["burn", "--product", "mira", "--kind", "full"], root)
            self.assertEqual(code, 1)
            (root / "out" / "mira" / "burntool" / "root.romfs").write_bytes(b"romfs")
            code = run_device(["burn", "--product", "mira", "--kind", "full"], root)
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
