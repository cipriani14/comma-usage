#!/usr/bin/env python3
import os

import uvicorn

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "127.0.0.1")
    # Auto-reload is for local development only; enable it with RELOAD=1.
    reload = os.getenv("RELOAD") == "1"
    print(f"Starting Comma Connect Drive Metrics Tracker on http://{host}:{port}")
    uvicorn.run(
        "backend.app.main:app",
        host=host,
        port=port,
        reload=reload,
        proxy_headers=os.getenv("BEHIND_PROXY") == "1",
        server_header=False,
    )
