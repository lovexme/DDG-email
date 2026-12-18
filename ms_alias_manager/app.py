#!/usr/bin/env python3
"""Loopback-only status page for the retired alias sidecar."""
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

app = FastAPI(title="Alias sidecar status", docs_url=None, redoc_url=None, openapi_url=None)

_STATUS = {"ok": True, "mode": "status_only", "automation_enabled": False}


@app.get("/", response_class=HTMLResponse)
def index():
    # The historical packaged UI offers retired automation and is not loaded.
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>别名服务状态</title><h1>别名服务状态</h1>"
        "<p>此服务仅显示本地状态。账号、任务和邮件接口均已停用。</p></html>"
    )


@app.get("/api/health")
def health():
    return _STATUS.copy()


@app.api_route("/api/{legacy_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def retired_api():
    raise HTTPException(status_code=410, detail="此接口已停用")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8897)
