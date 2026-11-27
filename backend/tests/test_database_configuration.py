from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import DateTime, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.application import create_app
from app.core.config import ConfigurationError, load_settings
from app.infrastructure.database import Base


def test_model_base_maps_utc_timestamps_decimals_and_named_constraints() -> None:
    class Example(Base):
        __tablename__ = "example"
        __table_args__ = (UniqueConstraint("code"),)

        id: Mapped[int] = mapped_column(primary_key=True)
        code: Mapped[str] = mapped_column(String(10))
        created_at: Mapped[datetime]
        amount: Mapped[Decimal]

    table = Base.metadata.tables[Example.__tablename__]
    Base.metadata.remove(table)
    assert isinstance(table.c.created_at.type, DateTime) and table.c.created_at.type.timezone
    assert isinstance(table.c.amount.type, Numeric) and table.c.amount.type.asdecimal
    assert {c.name for c in table.constraints} >= {"pk_example", "uq_example_code"}


@pytest.fixture
def database_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_HOST", "db")
    monkeypatch.setenv("DATABASE_PORT", "5432")
    monkeypatch.setenv("DATABASE_NAME", "test_database")
    monkeypatch.setenv("DATABASE_USER", "test_user")
    monkeypatch.setenv("DATABASE_PASSWORD", "test:@/?#%")
    monkeypatch.setenv("APP_ENVIRONMENT", "Development")
    monkeypatch.setenv("LOG_LEVEL", "INFO")


def test_database_url_preserves_special_characters(database_environment: None) -> None:
    settings = load_settings()
    url = settings.database_url

    assert url.password == "test:@/?#%"
    assert url.host == "db"
    assert url.port == 5432
    assert "test:@/?#%" not in url.render_as_string()
    assert "test:@/?#%" not in repr(settings)


@pytest.mark.parametrize("port", ["invalid", "0", "65536"])
def test_database_url_rejects_invalid_port(
    database_environment: None, monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    monkeypatch.setenv("DATABASE_PORT", port)

    with pytest.raises(ConfigurationError, match="DATABASE_PORT"):
        load_settings()


@pytest.mark.parametrize(
    "name", ["DATABASE_HOST", "DATABASE_NAME", "DATABASE_USER", "DATABASE_PASSWORD"]
)
def test_startup_requires_database_configuration(
    database_environment: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.delenv(name)

    with pytest.raises(ConfigurationError, match=name):
        create_app()


@pytest.mark.parametrize(
    ("name", "value"),
    [("APP_ENVIRONMENT", "Unknown"), ("LOG_LEVEL", "Unknown"), ("DATABASE_POOL_SIZE", "0")],
)
def test_startup_rejects_invalid_settings_without_values(
    database_environment: None, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigurationError) as error:
        create_app()

    assert name in str(error.value)
    assert value not in str(error.value)
    assert "test:@/?#%" not in str(error.value)
