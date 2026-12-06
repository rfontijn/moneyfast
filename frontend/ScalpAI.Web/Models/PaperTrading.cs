using System.Text.Json.Serialization;
using System.Globalization;

namespace ScalpAI.Web.Models;

/// <summary>The exact idempotency key and TASK-017C stored-signal lookup key.</summary>
public sealed record PaperSignalKey(
    [property: JsonPropertyName("instrument_id")] Guid InstrumentId,
    [property: JsonPropertyName("source")] string Source,
    [property: JsonPropertyName("timeframe")] string Timeframe,
    [property: JsonPropertyName("candle_open_time")] string CandleOpenTime,
    [property: JsonPropertyName("strategy_id")] string StrategyId,
    [property: JsonPropertyName("strategy_version")] string StrategyVersion)
{
    private const string UtcTimestampFormat = "yyyy-MM-dd'T'HH:mm:ss.ffffff'Z'";

    public static PaperSignalKey FromSignal(SignalDto signal) => new(
        signal.InstrumentId,
        signal.Source,
        signal.Timeframe,
        signal.CandleOpenTime.UtcDateTime.ToString(UtcTimestampFormat, CultureInfo.InvariantCulture),
        signal.StrategyId,
        signal.StrategyVersion);

    public bool IsValid() =>
        InstrumentId != Guid.Empty &&
        LatestSignalsResponse.HasText(Source) &&
        LatestSignalsResponse.HasText(Timeframe) &&
        LatestSignalsResponse.HasText(StrategyId) &&
        LatestSignalsResponse.HasText(StrategyVersion) &&
        DateTimeOffset.TryParseExact(
            CandleOpenTime,
            UtcTimestampFormat,
            CultureInfo.InvariantCulture,
            DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
            out _);

    public bool Matches(SignalDto signal) =>
        signal.CandleOpenTime.Offset == TimeSpan.Zero &&
        signal.CandleOpenTime.UtcDateTime.Ticks % 10 == 0 &&
        this == FromSignal(signal);
}

public sealed record CreatePaperProposalRequest(
    [property: JsonPropertyName("proposal_id")] Guid ProposalId,
    [property: JsonPropertyName("signal_key")] PaperSignalKey SignalKey);

public sealed class PaperProposalResponse
{
    [JsonPropertyName("proposal_id")]
    public required Guid ProposalId { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("instrument_id")]
    public required Guid InstrumentId { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("quote_asset")]
    public required string QuoteAsset { get; init; }

    [JsonPropertyName("reference_entry_price")]
    public required string ReferenceEntryPrice { get; init; }

    [JsonPropertyName("estimated_entry_fill")]
    public required string? EstimatedEntryFill { get; init; }

    [JsonPropertyName("estimated_stop_fill")]
    public required string? EstimatedStopFill { get; init; }

    [JsonPropertyName("estimated_target_fill")]
    public required string? EstimatedTargetFill { get; init; }

    [JsonPropertyName("quantity")]
    public required string? Quantity { get; init; }

    [JsonPropertyName("stop_loss")]
    public required string StopLoss { get; init; }

    [JsonPropertyName("take_profit")]
    public required string TakeProfit { get; init; }

    [JsonPropertyName("created_at")]
    public required DateTimeOffset CreatedAt { get; init; }

    [JsonPropertyName("updated_at")]
    public required DateTimeOffset UpdatedAt { get; init; }

    [JsonPropertyName("quote_observed_at")]
    public required DateTimeOffset QuoteObservedAt { get; init; }

    [JsonPropertyName("reasons")]
    public required IReadOnlyList<string> Reasons { get; init; }

    [JsonPropertyName("fill")]
    public SimulatedPaperFill? Fill { get; init; }

    public bool IsValid(Guid? expectedProposalId = null)
    {
        if ((expectedProposalId.HasValue && ProposalId != expectedProposalId.Value) ||
            !PaperProposalStatuses.All.Contains(Status, StringComparer.Ordinal) ||
            !LatestSignalsResponse.HasText(Source) ||
            !LatestSignalsResponse.HasText(QuoteAsset) ||
            !IsDecimal(ReferenceEntryPrice) ||
            !IsDecimal(EstimatedEntryFill) ||
            !IsDecimal(EstimatedStopFill) ||
            !IsDecimal(EstimatedTargetFill) ||
            !IsDecimal(Quantity) ||
            !IsDecimal(StopLoss) ||
            !IsDecimal(TakeProfit) ||
            !IsUtc(CreatedAt) || !IsUtc(UpdatedAt) || !IsUtc(QuoteObservedAt) ||
            UpdatedAt < CreatedAt ||
            Reasons is null || Reasons.Any(reason => !IsReasonCode(reason)))
        {
            return false;
        }

        if (Status == PaperProposalStatuses.Filled)
        {
            return Fill is not null && Fill.IsValidFor(this);
        }

        if (Fill is not null)
        {
            return false;
        }

        return Status == PaperProposalStatuses.Rejected
            ? Reasons.Count > 0
            : Reasons.Count == 0;
    }

    internal static bool IsDecimal(string? value) =>
        value is not null && SignalDto.IsDecimal(value);

    internal static bool IsReasonCode(string? value) =>
        value is { Length: > 0 and <= 80 } &&
        value.All(character =>
            character is >= 'a' and <= 'z' or >= 'A' and <= 'Z' or >= '0' and <= '9' or '_' or '-');

    internal static bool IsUtc(DateTimeOffset value) => value.Offset == TimeSpan.Zero;
}

public static class PaperProposalStatuses
{
    public const string Pending = "pending";
    public const string Filled = "filled";
    public const string Cancelled = "cancelled";
    public const string Rejected = "rejected";

    public static readonly string[] All = [Pending, Filled, Cancelled, Rejected];
}

public sealed class SimulatedPaperFill
{
    [JsonPropertyName("mode")]
    public required string Mode { get; init; }

    [JsonPropertyName("side")]
    public required string Side { get; init; }

    [JsonPropertyName("proposal_id")]
    public required Guid ProposalId { get; init; }

    [JsonPropertyName("instrument_id")]
    public required Guid InstrumentId { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("quote_asset")]
    public required string QuoteAsset { get; init; }

    [JsonPropertyName("filled_at")]
    public required DateTimeOffset FilledAt { get; init; }

    [JsonPropertyName("quantity")]
    public required string Quantity { get; init; }

    [JsonPropertyName("price")]
    public required string Price { get; init; }

    [JsonPropertyName("fee_rate")]
    public required string FeeRate { get; init; }

    [JsonPropertyName("notional")]
    public required string Notional { get; init; }

    [JsonPropertyName("fee")]
    public required string Fee { get; init; }

    [JsonPropertyName("total_cost")]
    public required string TotalCost { get; init; }

    internal bool IsValidFor(PaperProposalResponse proposal) =>
        Mode == "paper" && Side == "buy" &&
        ProposalId == proposal.ProposalId &&
        InstrumentId == proposal.InstrumentId &&
        Source == proposal.Source &&
        QuoteAsset == proposal.QuoteAsset &&
        PaperProposalResponse.IsUtc(FilledAt) &&
        PaperProposalResponse.IsDecimal(Quantity) &&
        PaperProposalResponse.IsDecimal(Price) &&
        PaperProposalResponse.IsDecimal(FeeRate) &&
        PaperProposalResponse.IsDecimal(Notional) &&
        PaperProposalResponse.IsDecimal(Fee) &&
        PaperProposalResponse.IsDecimal(TotalCost);
}
