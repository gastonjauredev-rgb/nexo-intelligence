from aiohttp import ClientConnectionError, ClientSSLError
from httpx2 import NetworkError, TimeoutException
from langchain_core.exceptions import OutputParserException
from langchain_core.tools import ToolException
from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError
from pinecone.exceptions import PineconeApiException, PineconeApiKeyError, PineconeConfigurationError

from nexo_cloud_rag.config import ConfigurationError
from nexo_cloud_rag.vectorstore import IncompatibleIndexError

from .state import FailureKind

TECHNICAL_RETRIES = {"timeout", "conexion", "proveedor_temporal", "recuperacion_documental"}


class MalformedOutput(ValueError):
    pass


OPERATIONAL_ERRORS = (
    TimeoutError, APITimeoutError, TimeoutException, ConnectionError, APIConnectionError,
    ClientConnectionError, NetworkError, APIStatusError, PineconeApiException, PineconeApiKeyError,
    ConfigurationError, IncompatibleIndexError, PineconeConfigurationError, ToolException,
    MalformedOutput, OutputParserException, APIResponseValidationError,
)

FAILURE_MESSAGES: dict[FailureKind, str] = {
    "timeout": "Se agotó el tiempo de espera.",
    "conexion": "Falló la conexión con el proveedor.",
    "proveedor_temporal": "El proveedor no está disponible temporalmente.",
    "recuperacion_documental": "No se pudo recuperar el fragmento solicitado.",
    "autenticacion": "El proveedor rechazó la autenticación o el acceso.",
    "configuracion": "Faltan credenciales o la configuración es incompatible.",
    "saldo": "El proveedor informó una cuota o un saldo insuficiente.",
    "proveedor_permanente": "El proveedor rechazó la operación.",
    "sin_resultados": "El especialista no devolvió un resultado.",
    "salida_malformada": "La salida del especialista no cumple el esquema esperado.",
    "validacion": "El resultado no superó la validación.",
}


def classify(error: Exception) -> tuple[FailureKind, bool]:
    if isinstance(error, (TimeoutError, APITimeoutError, TimeoutException)):
        return "timeout", True
    if isinstance(error, PineconeApiKeyError):
        return "autenticacion", False
    if isinstance(error, IncompatibleIndexError) and error.retryable:
        return "proveedor_temporal", True
    if isinstance(error, (ConfigurationError, IncompatibleIndexError, PineconeConfigurationError, ClientSSLError)):
        return "configuracion", False
    if isinstance(error, (APIStatusError, PineconeApiException)):
        status = error.status_code if isinstance(error, APIStatusError) else error.status
        if status in (401, 403):
            return "autenticacion", False
        pinecone_body = str(error.body).casefold() if isinstance(error, PineconeApiException) else ""
        if (status == 402 or getattr(error, "code", None) == "insufficient_quota"
                or status == 429 and any(term in pinecone_body for term in ("monthly", "billing", "insufficient_quota"))):
            return "saldo", False
        if status in (408, 409, 429) or isinstance(status, int) and 500 <= status < 600:
            return "proveedor_temporal", True
        return "proveedor_permanente", False
    if isinstance(error, (ConnectionError, APIConnectionError, ClientConnectionError, NetworkError)):
        return "conexion", True
    if isinstance(error, ToolException):
        return "recuperacion_documental", True
    return "salida_malformada", True
