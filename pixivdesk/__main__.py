"""允许 ``python -m pixivdesk`` 启动 GUI。"""

from pixivdesk.gui.app import main

if __name__ == "__main__":
    raise SystemExit(main())
