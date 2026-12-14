import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    max_pdf_bytes: int = 100 * 1024 * 1024
    pdf_timeout: int = 120
    model_base_url: str = ""
    model_name: str = ""
    model_api_key: str = field(default="", repr=False)
    model_connect_timeout: float = 5
    model_read_timeout: float = 60
    model_total_timeout: float = 75
    model_response_format: str = "none"
    diagnostics_dir: Path | None = None
    body_attempts: int = 3
    doi_enabled: bool = True
    doi_connect_timeout: float = 5
    doi_read_timeout: float = 15
    doi_attempts: int = 3
    doi_interval: float = 1
    crossref_mailto: str = field(default="", repr=False)
    local_base_url: str = ""
    model_reasoning_effort: str | None = None
    model_connection_id: str | None = None
    model_connection_version: int | None = None

    @property
    def model_configured(self):
        try:
            origin = urlsplit(self.model_base_url)
            valid_origin = (
                origin.scheme in {"http", "https"} and origin.hostname not in {None, "provider.example"}
                and not (origin.username or origin.password or origin.query or origin.fragment)
            )
        except ValueError:
            return False
        return valid_origin and all(
            value and not value.startswith("replace-with-") for value in (self.model_name, self.model_api_key)
        )

    @classmethod
    def load(cls):
        config = dotenv_values(ROOT / ".env", interpolate=False)

        def value(key, default=""):
            return os.environ.get(key, config.get(key) or default)

        return cls(
            data_dir=(ROOT / value("DATA_DIR", "var")).resolve(),
            max_pdf_bytes=max(1, int(value("MAX_PDF_MIB", "100"))) * 1024 * 1024,
            pdf_timeout=max(1, int(value("PDF_PARSE_TIMEOUT_S", "120"))),
            model_base_url=value("MODEL_BASE_URL").strip().rstrip("/"),
            model_name=value("MODEL_NAME").strip(),
            model_api_key=value("MODEL_API_KEY").strip(),
            model_connect_timeout=max(.1, float(value("MODEL_CONNECT_TIMEOUT_S", "5"))),
            model_read_timeout=max(.1, float(value("MODEL_READ_TIMEOUT_S", "60"))),
            model_total_timeout=max(.1, float(value("MODEL_TOTAL_TIMEOUT_S", "75"))),
            model_response_format=value("MODEL_RESPONSE_FORMAT", "none").strip().lower(),
            body_attempts=min(3, max(1, int(value("MODEL_BODY_ATTEMPTS", "3")))),
            doi_enabled=value("CROSSREF_ENABLED", "true").strip().lower() in {"1", "true", "yes"},
            doi_connect_timeout=max(.1, float(value("DOI_CONNECT_TIMEOUT_S", "5"))),
            doi_read_timeout=max(.1, float(value("DOI_READ_TIMEOUT_S", "15"))),
            doi_attempts=min(3, max(1, int(value("DOI_ATTEMPTS", "3")))),
            crossref_mailto=value("CROSSREF_MAILTO").strip(),
            local_base_url=value("LOCAL_BASE_URL").strip().rstrip("/"),
        )
