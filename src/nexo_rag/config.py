import os
from pathlib import Path

from dotenv import dotenv_values


PROJECT_DIRECTORY = Path(__file__).resolve().parents[2]
DATA_DIRECTORY = PROJECT_DIRECTORY / "data"
PERSIST_DIRECTORY = PROJECT_DIRECTORY / "vectorstore"
ENV_FILE = PROJECT_DIRECTORY / ".env"

CHUNK_SIZE = 800
MIN_CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
TOP_K = 4


def configured_model(name: str) -> str:
    for source in (os.environ, dotenv_values(ENV_FILE), dotenv_values(PROJECT_DIRECTORY / ".env.example")):
        if value := (source.get(name) or "").strip():
            return value
    raise ValueError(f"Falta configurar {name}")


EMBEDDING_MODEL = configured_model("EMBEDDING_MODEL")
TOKEN_ENCODING = "cl100k_base"
COLLECTION_NAME = "nexo_knowledge"
DEFAULT_CHAT_MODEL = configured_model("OPENAI_MODEL")
