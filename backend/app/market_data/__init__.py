"""Provider-independent market-data ingestion: interfaces, events and health.

Provider adapters live in ``app.market_data.providers`` and only publish
normalized domain models; nothing here calculates indicators or trades.
"""
