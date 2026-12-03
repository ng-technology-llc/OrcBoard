"""OrcBoard M1: a local page over Herdr's live state.

    python3 server.py            # http://127.0.0.1:7788
    ORCBOARD_PORT=7790 python3 server.py

Run it from inside a Herdr pane so the herdr CLI reaches the session.
"""

import web.app

if __name__ == "__main__":
    web.app.main()
