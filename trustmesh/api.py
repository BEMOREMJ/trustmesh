from fastapi import FastAPI

app = FastAPI(title="TrustMesh Stage 01")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "mode": "fixture"}
