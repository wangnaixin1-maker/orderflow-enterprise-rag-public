"""Explicit browser origins for the local OrderFlow workspace; no credential values."""
import os

from fastapi.middleware.cors import CORSMiddleware


def configure_cors(app, *, methods=("GET", "POST")):
    origins = [
        origin.strip()
        for origin in os.getenv(
            "ORDERFLOW_CORS_ORIGINS",
            "http://127.0.0.1:5173,http://localhost:5173",
        ).split(",")
        if origin.strip()
    ]
    if "*" in origins:
        raise ValueError("ORDERFLOW_CORS_ORIGINS 必须列出明确来源，不能使用 *")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=methods,
        allow_headers=["Authorization", "Content-Type", "Accept"],
    )
