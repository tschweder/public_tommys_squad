"""A tiny FastAPI app, used as a Project Outline fixture."""

from fastapi import FastAPI

app = FastAPI()


@app.get("/health")
def health():
    marker = "MARKER_fastapi_body"
    return {"ok": True, "marker": marker}


@app.post("/items")
def create_item():
    return {}
