"""Entry point: python -m tapegui [--mock]"""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tapegui", description="LTO tape drive manager")
    ap.add_argument("--mock", action="store_true", help="simulate a drive (no hardware needed)")
    ap.add_argument("--install-shortcuts", action="store_true",
                    help="create Desktop and Start menu shortcuts (Windows), then exit")
    ap.add_argument("--remove-shortcuts", action="store_true",
                    help="remove those shortcuts, then exit")
    args = ap.parse_args(argv)

    from . import shortcut
    if args.install_shortcuts or args.remove_shortcuts:
        return shortcut.run("remove" if args.remove_shortcuts else "install")
    shortcut.set_process_app_id()

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from .backend import create_backends
    from .catalog import Catalog
    from .config import Config, config_dir
    from .ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("Tape Drive Manager")
    app.setStyle("Fusion")
    app.setWindowIcon(QIcon(str(shortcut.ICON)))

    config = Config()
    backend, ltfs = create_backends(config, mock=args.mock or sys.platform != "win32")
    catalog = Catalog(config_dir() / ("catalog-mock.db" if args.mock else "catalog.db"))
    win = MainWindow(config, backend, ltfs, catalog, mock=args.mock or sys.platform != "win32")
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
