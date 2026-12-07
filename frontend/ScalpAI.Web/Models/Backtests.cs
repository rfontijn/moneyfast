using System.Text.Json.Serialization;

namespace ScalpAI.Web.Models;

public static class BacktestJobStatuses
{
    public const string Queued = "queued";
    public const string Running = "running";
    public const string Succeeded = "succeeded";
    public const string Failed = "failed";

    public static bool IsKnown(string? value) => value is Queued or Running or Succeeded or Failed;
}

public static class BacktestJobErrorCodes
{
    // The fixed job error codes stored by the TASK-024A backend; any other value is an invalid response.
    public static readonly IReadOnlyList<string> All =
    [
        "no_candles", "incomplete_candle_series", "invalid_backtest_input", "simulation_failed",
        "report_failed", "store_unavailable", "interrupted", "internal_error",
    ];

    public static bool IsKnown(string? value) => value is not null && All.Contains(value, StringComparer.Ordinal);
}

public static class BacktestFixedInputs
{
    // Fixed by TASK-024A; the backend chooses the strategy and the candle source itself.
    public const string Timeframe = "1m";
    public const string StrategyId = "ema_trend_rsi";
    public const string StrategyVersion = "1.0.0";
    public const string Source = "bitvavo_history";
    public const int WarmupCandles = 250;
}

internal sealed record BacktestAssumptionsRequest(
    [property: JsonPropertyName("price_step")] string PriceStep,
    [property: JsonPropertyName("quantity_step")] string QuantityStep,
    [property: JsonPropertyName("minimum_base_quantity")] string MinimumBaseQuantity,
    [property: JsonPropertyName("minimum_quote_notional")] string MinimumQuoteNotional,
    [property: JsonPropertyName("taker_fee_rate")] string TakerFeeRate,
    [property: JsonPropertyName("spread_fraction")] string SpreadFraction,
    [property: JsonPropertyName("slippage_fraction")] string SlippageFraction)
{
    internal IEnumerable<string> Values =>
    [
        PriceStep, QuantityStep, MinimumBaseQuantity, MinimumQuoteNotional,
        TakerFeeRate, SpreadFraction, SlippageFraction,
    ];
}

internal sealed record BacktestCreateRequest(
    [property: JsonPropertyName("job_id")] Guid JobId,
    [property: JsonPropertyName("market")] string Market,
    [property: JsonPropertyName("timeframe")] string Timeframe,
    [property: JsonPropertyName("start")] DateTimeOffset Start,
    [property: JsonPropertyName("end")] DateTimeOffset End,
    [property: JsonPropertyName("starting_cash")] string StartingCash,
    [property: JsonPropertyName("desired_quantity")] string DesiredQuantity,
    [property: JsonPropertyName("assumptions")] BacktestAssumptionsRequest Assumptions,
    [property: JsonPropertyName("actor")] string Actor);

public class BacktestJobResponse
{
    [JsonPropertyName("id")]
    public required Guid Id { get; init; }

    [JsonPropertyName("market")]
    public required string Market { get; init; }

    [JsonPropertyName("timeframe")]
    public required string Timeframe { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("range_start")]
    public required DateTimeOffset RangeStart { get; init; }

    [JsonPropertyName("range_end")]
    public required DateTimeOffset RangeEnd { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("requested_by")]
    public required string RequestedBy { get; init; }

    [JsonPropertyName("created_at")]
    public required DateTimeOffset CreatedAt { get; init; }

    [JsonPropertyName("started_at")]
    public required DateTimeOffset? StartedAt { get; init; }

    [JsonPropertyName("finished_at")]
    public required DateTimeOffset? FinishedAt { get; init; }

    [JsonPropertyName("error_code")]
    public required string? ErrorCode { get; init; }

    [JsonPropertyName("report_available")]
    public required bool ReportAvailable { get; init; }

    internal virtual bool IsValid() =>
        Id != Guid.Empty &&
        AdminJobValues.IsMarket(Market) &&
        Timeframe == BacktestFixedInputs.Timeframe &&
        AdminJobValues.IsCode(Source) &&
        AdminJobValues.IsUtc(RangeStart) && AdminJobValues.IsUtc(RangeEnd) && RangeStart < RangeEnd &&
        BacktestJobStatuses.IsKnown(Status) &&
        RuntimeComponentUpdateRequest.IsValidActor(RequestedBy) &&
        AdminJobValues.IsUtc(CreatedAt) && AdminJobValues.IsUtc(StartedAt) && AdminJobValues.IsUtc(FinishedAt) &&
        (ErrorCode is null || BacktestJobErrorCodes.IsKnown(ErrorCode));
}

public sealed class BacktestJobDetailResponse : BacktestJobResponse
{
    [JsonPropertyName("report")]
    public required BacktestReport? Report { get; init; }

    // A report is only shown for a succeeded job; any other combination is an invalid response.
    internal override bool IsValid() =>
        base.IsValid() &&
        (Report is null || (Status == BacktestJobStatuses.Succeeded && Report.IsValid())) &&
        (Status != BacktestJobStatuses.Succeeded || Report is not null) &&
        ReportAvailable == (Report is not null);
}

// The report also holds strategy, signal and indicator settings; this page does not show them.
[JsonUnmappedMemberHandling(JsonUnmappedMemberHandling.Skip)]
public sealed class BacktestReport
{
    [JsonPropertyName("config")]
    public required BacktestReportConfig Config { get; init; }

    [JsonPropertyName("strategy_id")]
    public required string StrategyId { get; init; }

    [JsonPropertyName("strategy_version")]
    public required string StrategyVersion { get; init; }

    [JsonPropertyName("data_start")]
    public required DateTimeOffset DataStart { get; init; }

    [JsonPropertyName("warmup_candle_count")]
    public required long WarmupCandleCount { get; init; }

    [JsonPropertyName("trading_candle_count")]
    public required long TradingCandleCount { get; init; }

    [JsonPropertyName("financials")]
    public required BacktestFinancials Financials { get; init; }

    [JsonPropertyName("trades")]
    public required BacktestTrades Trades { get; init; }

    [JsonPropertyName("drawdown")]
    public required BacktestDrawdown Drawdown { get; init; }

    internal bool IsValid() =>
        Config is not null && Config.IsValid() &&
        AdminJobValues.IsCode(StrategyId) &&
        StrategyVersion is { Length: > 0 and <= 32 } && StrategyVersion.All(c => c is >= '0' and <= '9' or '.') &&
        AdminJobValues.IsUtc(DataStart) &&
        WarmupCandleCount >= 0 && TradingCandleCount >= 1 &&
        Financials is not null && Financials.IsValid() &&
        Trades is not null && Trades.IsValid() &&
        Drawdown is not null && Drawdown.IsValid();
}

public sealed class BacktestReportConfig
{
    [JsonPropertyName("instrument_id")]
    public required Guid InstrumentId { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("timeframe")]
    public required string Timeframe { get; init; }

    [JsonPropertyName("quote_asset")]
    public required string QuoteAsset { get; init; }

    [JsonPropertyName("start")]
    public required DateTimeOffset Start { get; init; }

    [JsonPropertyName("end")]
    public required DateTimeOffset End { get; init; }

    [JsonPropertyName("starting_cash")]
    public required string StartingCash { get; init; }

    [JsonPropertyName("desired_quantity")]
    public required string DesiredQuantity { get; init; }

    [JsonPropertyName("assumptions")]
    public required BacktestReportAssumptions Assumptions { get; init; }

    internal bool IsValid() =>
        AdminJobValues.IsCode(Source) &&
        Timeframe == BacktestFixedInputs.Timeframe &&
        QuoteAsset is { Length: > 0 and <= 20 } &&
        QuoteAsset.All(c => c is >= 'A' and <= 'Z' or >= '0' and <= '9' or '.' or '_' or '-') &&
        AdminJobValues.IsUtc(Start) && AdminJobValues.IsUtc(End) && Start < End &&
        DecimalText.IsValidNonNegativeResponseValue(StartingCash) &&
        DecimalText.IsValidNonNegativeResponseValue(DesiredQuantity) &&
        Assumptions is not null && Assumptions.IsValid();
}

public sealed class BacktestReportAssumptions
{
    [JsonPropertyName("origin")]
    public required string Origin { get; init; }

    [JsonPropertyName("price_step")]
    public required string PriceStep { get; init; }

    [JsonPropertyName("quantity_step")]
    public required string QuantityStep { get; init; }

    [JsonPropertyName("minimum_base_quantity")]
    public required string MinimumBaseQuantity { get; init; }

    [JsonPropertyName("minimum_quote_notional")]
    public required string MinimumQuoteNotional { get; init; }

    [JsonPropertyName("taker_fee_rate")]
    public required string TakerFeeRate { get; init; }

    [JsonPropertyName("spread_fraction")]
    public required string SpreadFraction { get; init; }

    [JsonPropertyName("slippage_fraction")]
    public required string SlippageFraction { get; init; }

    internal bool IsValid() =>
        Origin == "static_simulation" &&
        new[]
        {
            PriceStep, QuantityStep, MinimumBaseQuantity, MinimumQuoteNotional,
            TakerFeeRate, SpreadFraction, SlippageFraction,
        }.All(DecimalText.IsValidNonNegativeResponseValue);
}

public sealed class BacktestFinancials
{
    [JsonPropertyName("starting_cash")]
    public required string StartingCash { get; init; }

    [JsonPropertyName("final_cash")]
    public required string FinalCash { get; init; }

    [JsonPropertyName("final_equity")]
    public required string FinalEquity { get; init; }

    [JsonPropertyName("realized_pnl")]
    public required string RealizedPnl { get; init; }

    [JsonPropertyName("unrealized_pnl")]
    public required string UnrealizedPnl { get; init; }

    [JsonPropertyName("total_pnl")]
    public required string TotalPnl { get; init; }

    [JsonPropertyName("total_return")]
    public required string TotalReturn { get; init; }

    [JsonPropertyName("total_fees_paid")]
    public required string TotalFeesPaid { get; init; }

    [JsonPropertyName("open_position_valued")]
    public required bool OpenPositionValued { get; init; }

    [JsonPropertyName("open_position_quantity")]
    public required string OpenPositionQuantity { get; init; }

    [JsonPropertyName("open_position_net_value")]
    public required string? OpenPositionNetValue { get; init; }

    [JsonPropertyName("open_position_entry_cost")]
    public required string? OpenPositionEntryCost { get; init; }

    internal bool IsValid() =>
        DecimalText.IsValidNonNegativeResponseValue(StartingCash) &&
        DecimalText.IsValidNonNegativeResponseValue(FinalCash) &&
        DecimalText.IsValidNonNegativeResponseValue(FinalEquity) &&
        DecimalText.IsValidResponseValue(RealizedPnl) &&
        DecimalText.IsValidResponseValue(UnrealizedPnl) &&
        DecimalText.IsValidResponseValue(TotalPnl) &&
        DecimalText.IsValidResponseValue(TotalReturn) &&
        DecimalText.IsValidNonNegativeResponseValue(TotalFeesPaid) &&
        DecimalText.IsValidNonNegativeResponseValue(OpenPositionQuantity) &&
        DecimalText.IsValidOptionalResponseValue(OpenPositionNetValue, nonNegative: true) &&
        DecimalText.IsValidOptionalResponseValue(OpenPositionEntryCost, nonNegative: true);
}

public sealed class BacktestTrades
{
    [JsonPropertyName("fill_count")]
    public required long FillCount { get; init; }

    [JsonPropertyName("closed_trade_count")]
    public required long ClosedTradeCount { get; init; }

    [JsonPropertyName("winning_trade_count")]
    public required long WinningTradeCount { get; init; }

    [JsonPropertyName("losing_trade_count")]
    public required long LosingTradeCount { get; init; }

    [JsonPropertyName("break_even_trade_count")]
    public required long BreakEvenTradeCount { get; init; }

    [JsonPropertyName("win_rate")]
    public required string? WinRate { get; init; }

    [JsonPropertyName("gross_profit")]
    public required string GrossProfit { get; init; }

    [JsonPropertyName("gross_loss")]
    public required string GrossLoss { get; init; }

    [JsonPropertyName("profit_factor")]
    public required string? ProfitFactor { get; init; }

    [JsonPropertyName("average_trade_pnl")]
    public required string? AverageTradePnl { get; init; }

    [JsonPropertyName("rejected_entry_count")]
    public required long RejectedEntryCount { get; init; }

    [JsonPropertyName("rejected_entries_by_reason")]
    public required IReadOnlyList<BacktestRejectedEntries> RejectedEntriesByReason { get; init; }

    internal bool IsValid() =>
        FillCount >= 0 && ClosedTradeCount >= 0 && WinningTradeCount >= 0 &&
        LosingTradeCount >= 0 && BreakEvenTradeCount >= 0 && RejectedEntryCount >= 0 &&
        DecimalText.IsValidOptionalResponseValue(WinRate, nonNegative: true) &&
        DecimalText.IsValidNonNegativeResponseValue(GrossProfit) &&
        DecimalText.IsValidNonNegativeResponseValue(GrossLoss) &&
        DecimalText.IsValidOptionalResponseValue(ProfitFactor, nonNegative: true) &&
        DecimalText.IsValidOptionalResponseValue(AverageTradePnl) &&
        RejectedEntriesByReason is { Count: <= 32 } &&
        RejectedEntriesByReason.All(item => item is not null && AdminJobValues.IsCode(item.Reason) && item.Count >= 0);
}

public sealed class BacktestRejectedEntries
{
    [JsonPropertyName("reason")]
    public required string Reason { get; init; }

    [JsonPropertyName("count")]
    public required long Count { get; init; }
}

public sealed class BacktestDrawdown
{
    [JsonPropertyName("max_drawdown_fraction")]
    public required string MaxDrawdownFraction { get; init; }

    [JsonPropertyName("max_drawdown_amount")]
    public required string MaxDrawdownAmount { get; init; }

    [JsonPropertyName("peak_time")]
    public required DateTimeOffset? PeakTime { get; init; }

    [JsonPropertyName("trough_time")]
    public required DateTimeOffset? TroughTime { get; init; }

    [JsonPropertyName("peak_equity")]
    public required string? PeakEquity { get; init; }

    [JsonPropertyName("trough_equity")]
    public required string? TroughEquity { get; init; }

    internal bool IsValid() =>
        DecimalText.IsValidNonNegativeResponseValue(MaxDrawdownFraction) &&
        DecimalText.IsValidNonNegativeResponseValue(MaxDrawdownAmount) &&
        AdminJobValues.IsUtc(PeakTime) && AdminJobValues.IsUtc(TroughTime) &&
        DecimalText.IsValidOptionalResponseValue(PeakEquity, nonNegative: true) &&
        DecimalText.IsValidOptionalResponseValue(TroughEquity, nonNegative: true);
}
