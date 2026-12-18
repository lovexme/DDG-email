"""Disabled legacy mailbox transport; retained only as a local migration stub."""
import sys

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True, "mode": "disabled"}, headers={"Cache-Control": "no-store"})


@app.post("/v1/fetch")
def legacy_fetch_disabled():
    return JSONResponse({"ok": False, "error": "disabled"}, status_code=410,
                        headers={"Cache-Control": "no-store"})


def main():
    import uvicorn
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 2553
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning",
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
