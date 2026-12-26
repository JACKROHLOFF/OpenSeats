#!/usr/bin/env python3
"""Entry point for CoursePilot (USC seat alarms + degree planning)."""

from __future__ import annotations

import logging
import os

from usc_alarm.web import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

app = create_app()

if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    debug = os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"}

    if debug:
        # Reloader disabled: it forks a second process, which would run a
        # duplicate poller and send duplicate notifications.
        app.run(host=host, port=port, debug=True, use_reloader=False)
    else:
        from waitress import serve

        logging.getLogger(__name__).info(
            "Serving on http://%s:%d (waitress)", host, port
        )
        serve(app, host=host, port=port, threads=4)
