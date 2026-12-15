"""Inventory the exact worker interpreter, including private distro packages."""
import importlib
import json
import platform
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def inventory():
    packages = {}
    for package, module in (("pdfplumber", "pdfplumber"), ("pdfminer.six", "pdfminer"),
                            ("pypdfium2", "pypdfium2"), ("Pillow", "PIL"),
                            ("cryptography", "cryptography")):
        mod = importlib.import_module(module)
        try:
            release = version(package)
        except PackageNotFoundError:
            release = getattr(mod, "__version__", None)
        if not release:
            raise RuntimeError(f"unidentified package: {package}")
        packages[package] = {"version": release, "path": str(Path(mod.__file__).resolve())}
    return {"architecture": platform.machine(), "kernel": platform.release(),
            "python": sys.version.split()[0], "packages": packages}


if __name__ == "__main__":
    print(json.dumps(inventory(), indent=2))
