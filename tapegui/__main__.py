"""Entry point: python -m tapegui [--mock]"""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tapegui", description="LTO tape drive manager")
    ap.add_argument("--mock", action="store_true", help="simulate a drive (no hardware needed)")
    args = ap.parse_args(argv)

    from PySide6.QtWidgets import QApplication

    from .backend import create_backends
    from .catalog import Catalog
    from .config import Config, config_dir
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Tape Drive Manager")
    app.setStyle("Fusion")

    config = Config()
    backend, ltfs = create_backends(config, mock=args.mock or sys.platform != "win32")
    catalog = Catalog(config_dir() / ("catalog-mock.db" if args.mock else "catalog.db"))
    win = MainWindow(config, backend, ltfs, catalog, mock=args.mock or sys.platform != "win32")
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
