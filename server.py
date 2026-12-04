"""OrcBoard M1: a local page over Herdr's live state.

    python3 server.py            # http://127.0.0.1:7788，用默认数据目录，就是线上那一份
    另起一份看看：照 docs/readonly.md 第 3 节做只读副本，用它给的环境变量起，
    只换 ORCBOARD_PORT 不换数据目录的那一份起不来。

Run it from inside a Herdr pane so the herdr CLI reaches the session.
"""

import web.app

if __name__ == "__main__":
    web.app.main()
