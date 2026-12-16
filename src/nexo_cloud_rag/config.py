import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from nexo_rag.config import EMBEDDING_MODEL

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
DIMENSION = 1536
METRIC = "cosine"
CLOUD = "aws"
REGION = "us-east-1"
INDEX_NAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,43}[a-z0-9])?")


class ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class PineconeConfig:
    api_key: str = field(repr=False)
    index_name: str
    namespace: str


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(f"Falta configurar {name}.")
    return value


def load_config(env_file: Path = ENV_FILE) -> PineconeConfig:
    load_dotenv(env_file)
    api_key = _required("PINECONE_API_KEY")
    index_name = _required("INDEX_NAME")
    namespace = _required("PINECONE_NAMESPACE")
    if not INDEX_NAME_PATTERN.fullmatch(index_name):
        raise ConfigurationError(
            "INDEX_NAME debe tener entre 1 y 45 caracteres y usar minúsculas ASCII, "
            "números o guiones internos."
        )
    if any(not char.isprintable() for char in namespace):
        raise ConfigurationError("PINECONE_NAMESPACE contiene caracteres de control.")
    return PineconeConfig(api_key=api_key, index_name=index_name, namespace=namespace)
