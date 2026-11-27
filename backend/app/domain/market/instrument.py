"""Tradable instruments and their provider-specific identifiers."""

from typing import Self

from pydantic import Field, model_validator

from app.domain.market.values import (
    AssetCode,
    DataSourceId,
    DomainModel,
    ExternalId,
    InstrumentId,
    InstrumentSymbol,
    MarketType,
    new_instrument_id,
)


class Instrument(DomainModel):
    """Generic instrument identity, independent of any data provider."""

    id: InstrumentId = Field(default_factory=new_instrument_id)
    symbol: InstrumentSymbol
    base_asset: AssetCode
    quote_asset: AssetCode
    market_type: MarketType
    is_active: bool = True

    @model_validator(mode="after")
    def _validate_assets(self) -> Self:
        if self.base_asset == self.quote_asset:
            raise ValueError("base_asset and quote_asset must differ")
        return self


class ProviderInstrumentMapping(DomainModel):
    """Maps a provider's own market identifier to a generic instrument."""

    instrument_id: InstrumentId
    source: DataSourceId
    external_id: ExternalId
