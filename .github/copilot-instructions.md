# ScalpAI - GitHub Copilot Instructions

## 1. Project Overview

ScalpAI is an AI-assisted trading intelligence platform.

The application analyzes financial markets, identifies potential
short-term trading opportunities and generates trading signals.

The initial market is cryptocurrency through Bitvavo.
The architecture must support additional asset classes, including stocks.

The application is advisory only:
- No autonomous live trading.
- All trades require explicit user approval.
- Paper trading is the default execution mode.
- Live execution must remain disabled unless explicitly configured.

## 2. Architecture

The solution uses a modular monolith architecture.

Frontend:
- Blazor Web App
- .NET 10 LTS
- C#
- SignalR for realtime updates
- Typed API clients

Backend:
- Python 3.14
- FastAPI
- Pydantic
- SQLAlchemy 2
- PostgreSQL
- Alembic

Infrastructure:
- Docker
- Docker Compose
- Environment-based configuration

The Python backend owns all business logic related to:
- Market data
- Technical indicators
- Trading strategies
- Machine learning
- Signal generation
- Risk management
- Backtesting
- Paper trading

The Blazor frontend is responsible for presentation
and user interaction only.

Never implement trading calculations in the frontend.

## 3. Design Principles

- Follow SOLID principles where appropriate.
- Prefer composition over inheritance.
- Keep modules loosely coupled.
- Use dependency injection.
- Use asynchronous I/O for network operations.
- Use explicit interfaces and typed contracts.
- Keep business logic independent of infrastructure.
- Avoid premature microservice architecture.
- Avoid unnecessary abstractions.

## 4. Market Data

Market data providers must implement a common abstraction.

The initial provider is Bitvavo.

Do not couple the strategy engine to Bitvavo-specific
models or APIs.

All market data must be normalized into internal domain models.

Requirements:
- Support WebSocket connections.
- Handle reconnects.
- Handle missing and delayed data.
- Detect stale market data.
- Validate incoming messages.
- Persist finalized candles.
- Distinguish open candles from closed candles.
- Use UTC internally.

Never generate trading signals using incomplete candle data
unless the strategy explicitly supports intrabar analysis.

## 5. Financial Calculations

Financial calculations must use appropriate decimal precision.

Use Decimal for monetary values and order quantities.
Avoid floating-point arithmetic for financial transactions.

All calculations must account for:
- Trading fees
- Bid/ask spread
- Slippage
- Minimum order size
- Price and quantity precision

Never assume that a theoretical trade price is an executable price.

## 6. Trading Strategies

Strategies must be independent modules.

Each strategy must:
- Have a unique identifier.
- Have explicit configuration.
- Define supported timeframes.
- Define required market data.
- Produce deterministic results where possible.
- Include unit tests.
- Document its entry and exit conditions.

A strategy must never execute an order directly.

Strategies generate analysis results.
The signal engine evaluates these results.

## 7. Signal Generation

A signal must contain:
- Instrument
- Direction (LONG / SHORT / NONE)
- Timestamp
- Timeframe
- Entry price
- Stop-loss
- Take-profit
- Strategy identifier
- Signal score
- Supporting indicators
- Signal explanation

Distinguish between:
- Technical score
- Model confidence
- Statistically validated probability

Never present a heuristic score as a probability.

Signals must be traceable to their underlying market data
and strategy version.

## 8. AI and Machine Learning

Start with deterministic technical strategies.

Machine learning must be introduced only after:
- Historical data is available.
- Data quality has been validated.
- A baseline strategy exists.
- Backtesting infrastructure is available.

Prevent:
- Look-ahead bias
- Data leakage
- Survivorship bias
- Overfitting
- Unrealistic execution assumptions

Use chronological train, validation and test datasets.

Include transaction fees, spread and slippage in evaluation.

Never claim a strategy is profitable based only on training results.

LLMs must not directly control trade execution.

## 9. Risk Management

Risk management is mandatory.

The risk engine must validate every proposed trade.

Requirements:
- Maximum risk per trade.
- Maximum daily loss.
- Maximum open positions.
- Maximum exposure per instrument.
- Minimum risk/reward ratio.
- Stop-loss validation.

Default execution mode: PAPER.

Live trading must be explicitly disabled by default.

The frontend must never be able to bypass risk validation.

## 10. API and Contracts

Use Pydantic models for backend API contracts.

Expose a versioned API under /api/v1.

Use REST for commands and queries.
Use WebSocket or SignalR for realtime updates.

Maintain consistent naming and explicit types.

Document API changes through OpenAPI.

## 11. Database

Use SQLAlchemy 2 and Alembic.

Store timestamps in UTC.

Separate market data, signals, strategy configurations
and paper trading records.

Use database migrations for schema changes.

Never modify production schemas outside migrations.

## 12. Testing

Python:
- pytest
- pytest-asyncio
- Unit tests
- Integration tests

.NET:
- xUnit
- Integration tests for API clients
- Component tests where useful

Every new strategy must have tests for:
- Positive entry conditions
- Negative entry conditions
- Boundary conditions
- Missing market data
- Invalid market data

Financial calculations must include deterministic tests.

Never use live exchange accounts in automated tests.

## 13. Security

- Never commit API keys or secrets.
- Use environment variables for local configuration.
- Never log credentials or sensitive account data.
- Use read-only exchange API credentials where possible.
- Do not request withdrawal permissions.
- Keep live execution disabled by default.

## 14. Development Workflow

Before implementing a feature:
1. Inspect the existing architecture.
2. Identify the affected modules.
3. Explain the implementation approach.
4. Identify required tests.
5. Implement only the requested scope.

After implementation:
1. Run relevant tests.
2. Run linting and formatting.
3. Check typing.
4. Report changed files.
5. Report any remaining limitations.

Do not introduce new dependencies without explaining why.

Do not silently change existing architecture decisions.

## 15. Code Quality

Python:
- Type hints everywhere.
- Ruff for linting and formatting.
- Pytest for testing.
- Clear separation of domain and infrastructure code.

C#:
- Nullable reference types enabled.
- Async/await for I/O.
- Dependency injection.
- Strongly typed API contracts.
- Follow standard .NET conventions.

Prefer readable and maintainable code over clever implementations.
