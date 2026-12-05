using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace ScalpAI.Web.Models;

/// <summary>
/// Mirrors the backend <c>LatestSignals</c> contract from <c>GET /api/v1/signals/latest</c>.
/// Financial values stay the exact decimal strings produced by Python; they are displayed, never
/// parsed into binary floating point or recalculated. Fields the dashboard does not show (such as
/// strategy and signal configuration) are intentionally not mapped.
/// </summary>
public sealed class LatestSignalsResponse
{
    [JsonPropertyName("scan_id")]
    public required Guid ScanId { get; init; }

    [JsonPropertyName("as_of")]
    public required DateTimeOffset AsOf { get; init; }

    [JsonPropertyName("checked_at")]
    public required DateTimeOffset CheckedAt { get; init; }

    [JsonPropertyName("strategy_id")]
    public required string StrategyId { get; init; }

    [JsonPropertyName("strategy_version")]
    public required string StrategyVersion { get; init; }

    [JsonPropertyName("items")]
    public required IReadOnlyList<LatestSignalItem> Items { get; init; }

    /// <summary>
    /// Checks the invariants the backend guarantees. JSON presence checks alone do not reject
    /// explicit nulls or unknown statuses, so a response failing this check is a contract error.
    /// </summary>
    public bool IsValid() =>
        HasText(StrategyId) && HasText(StrategyVersion) && Items is not null &&
        Items.All(item => item is not null && item.IsValid());

    internal static bool HasText(string? value) => !string.IsNullOrWhiteSpace(value);

    internal static bool AllText(IReadOnlyList<string>? values) =>
        values is not null && values.All(HasText);
}

public static class LatestSignalStatuses
{
    public const string Signal = "signal";
    public const string NoSignal = "no_signal";
    public const string NotCurrent = "not_current";
}

public sealed class LatestSignalItem
{
    [JsonPropertyName("target")]
    public required ScanTargetDto Target { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("reasons")]
    public required IReadOnlyList<string> Reasons { get; init; }

    [JsonPropertyName("evaluation")]
    public StrategyEvaluationDto? Evaluation { get; init; }

    [JsonPropertyName("signal")]
    public SignalDto? Signal { get; init; }

    internal bool IsValid()
    {
        if (Target is null || !Target.IsValid() || !LatestSignalsResponse.AllText(Reasons))
        {
            return false;
        }

        return Status switch
        {
            LatestSignalStatuses.NotCurrent => Evaluation is null && Signal is null,
            LatestSignalStatuses.NoSignal => Evaluation is not null && Evaluation.IsValid() && Signal is null,
            LatestSignalStatuses.Signal =>
                Evaluation is not null && Evaluation.IsValid() &&
                Signal is not null && Signal.IsValidFor(Target),
            _ => false,
        };
    }
}

public sealed class ScanTargetDto
{
    [JsonPropertyName("instrument_id")]
    public required Guid InstrumentId { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("timeframe")]
    public required string Timeframe { get; init; }

    internal bool IsValid() => LatestSignalsResponse.HasText(Source) && LatestSignalsResponse.HasText(Timeframe);
}

public sealed class ConditionResultDto
{
    [JsonPropertyName("name")]
    public required string Name { get; init; }

    [JsonPropertyName("passed")]
    public required bool Passed { get; init; }
}

public sealed class StrategyEvaluationDto
{
    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("direction")]
    public required string Direction { get; init; }

    [JsonPropertyName("entry_conditions")]
    public required IReadOnlyList<ConditionResultDto> EntryConditions { get; init; }

    [JsonPropertyName("exit_conditions")]
    public required IReadOnlyList<ConditionResultDto> ExitConditions { get; init; }

    [JsonPropertyName("exit_long")]
    public required bool? ExitLong { get; init; }

    [JsonPropertyName("reasons")]
    public required IReadOnlyList<string> Reasons { get; init; }

    [JsonPropertyName("explanation")]
    public required string Explanation { get; init; }

    internal bool IsValid() =>
        LatestSignalsResponse.HasText(Status) && LatestSignalsResponse.HasText(Direction) &&
        ValidConditions(EntryConditions) && ValidConditions(ExitConditions) &&
        LatestSignalsResponse.AllText(Reasons) && Explanation is not null;

    private static bool ValidConditions(IReadOnlyList<ConditionResultDto>? conditions) =>
        conditions is not null &&
        conditions.All(condition => condition is not null && LatestSignalsResponse.HasText(condition.Name));
}

public sealed partial class SignalDto
{
    public const string Long = "long";

    [JsonPropertyName("instrument_id")]
    public required Guid InstrumentId { get; init; }

    [JsonPropertyName("source")]
    public required string Source { get; init; }

    [JsonPropertyName("timeframe")]
    public required string Timeframe { get; init; }

    [JsonPropertyName("candle_open_time")]
    public required DateTimeOffset CandleOpenTime { get; init; }

    [JsonPropertyName("candle_close_time")]
    public required DateTimeOffset CandleCloseTime { get; init; }

    [JsonPropertyName("signal_time")]
    public required DateTimeOffset SignalTime { get; init; }

    [JsonPropertyName("direction")]
    public required string Direction { get; init; }

    [JsonPropertyName("strategy_id")]
    public required string StrategyId { get; init; }

    [JsonPropertyName("strategy_version")]
    public required string StrategyVersion { get; init; }

    [JsonPropertyName("reference_entry_price")]
    public required string ReferenceEntryPrice { get; init; }

    [JsonPropertyName("stop_loss")]
    public required string StopLoss { get; init; }

    [JsonPropertyName("take_profit")]
    public required string TakeProfit { get; init; }

    [JsonPropertyName("technical_score")]
    public required string TechnicalScore { get; init; }

    /// <summary>Ordered <c>[name, decimal string]</c> pairs, exactly as the backend sends them.</summary>
    [JsonPropertyName("supporting_indicators")]
    public required IReadOnlyList<IReadOnlyList<string>> SupportingIndicators { get; init; }

    [JsonPropertyName("explanation")]
    public required string Explanation { get; init; }

    internal bool IsValidFor(ScanTargetDto target) =>
        InstrumentId == target.InstrumentId && Source == target.Source && Timeframe == target.Timeframe &&
        Direction == Long &&
        LatestSignalsResponse.HasText(StrategyId) && LatestSignalsResponse.HasText(StrategyVersion) &&
        IsDecimal(ReferenceEntryPrice) && IsDecimal(StopLoss) && IsDecimal(TakeProfit) &&
        IsDecimal(TechnicalScore) &&
        SupportingIndicators is not null &&
        SupportingIndicators.All(pair =>
            pair is { Count: 2 } && LatestSignalsResponse.HasText(pair[0]) && IsDecimal(pair[1])) &&
        Explanation is not null;

    /// <summary>Accepts the textual forms of a finite Python <c>Decimal</c>, including exponents.</summary>
    public static bool IsDecimal(string? value) => value is not null && DecimalText().IsMatch(value);

    // ASCII digits only (.NET's \d also matches other Unicode digits) and \z, because $ also
    // matches before a trailing newline.
    [GeneratedRegex(@"^-?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?\z", RegexOptions.CultureInvariant)]
    private static partial Regex DecimalText();
}
