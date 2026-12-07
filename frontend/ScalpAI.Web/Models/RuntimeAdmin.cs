using System.Text.Json.Serialization;

namespace ScalpAI.Web.Models;

public static class RuntimeComponentIds
{
    public const string MarketDataStream = "market_data_stream";
    public const string CandleAggregation = "candle_aggregation";
    public const string MarketScanner = "market_scanner";
    public const string SignalPersistence = "signal_persistence";
    public const string PaperTrading = "paper_trading";

    internal const int Count = 5;

    public static bool IsKnown(string? id) =>
        id is MarketDataStream or CandleAggregation or MarketScanner or SignalPersistence or PaperTrading;
}

public sealed class RuntimeStatusResponse
{
    [JsonPropertyName("desired_state_available")]
    public required bool DesiredStateAvailable { get; init; }

    [JsonPropertyName("components")]
    public required IReadOnlyList<RuntimeComponentResponse> Components { get; init; }

    internal bool IsValid() =>
        Components is { Count: RuntimeComponentIds.Count } &&
        Components.All(component => component is not null && component.IsValid()) &&
        Components.Select(component => component.Id).Distinct(StringComparer.Ordinal).Count() ==
        RuntimeComponentIds.Count;
}

public sealed class RuntimeComponentResponse
{
    [JsonPropertyName("id")]
    public required string Id { get; init; }

    [JsonPropertyName("allowed")]
    public required bool Allowed { get; init; }

    [JsonPropertyName("desired")]
    public required bool Desired { get; init; }

    [JsonPropertyName("actual")]
    public required string Actual { get; init; }

    [JsonPropertyName("requires")]
    public required IReadOnlyList<string> Requires { get; init; }

    [JsonPropertyName("required_by")]
    public required IReadOnlyList<string> RequiredBy { get; init; }

    [JsonPropertyName("version")]
    public required long Version { get; init; }

    [JsonPropertyName("updated_at")]
    public required DateTimeOffset? UpdatedAt { get; init; }

    [JsonPropertyName("updated_by")]
    public required string? UpdatedBy { get; init; }

    [JsonPropertyName("error_code")]
    public required string? ErrorCode { get; init; }

    internal bool IsValid() =>
        RuntimeComponentIds.IsKnown(Id) &&
        Actual is "disabled" or "starting" or "running" or "stopping" or "stopped" or "failed" &&
        Version >= 0 &&
        (UpdatedAt is null || UpdatedAt.Value.Offset == TimeSpan.Zero) &&
        (UpdatedBy is null || RuntimeComponentUpdateRequest.IsValidActor(UpdatedBy)) &&
        Requires is not null && Requires.All(RuntimeComponentIds.IsKnown) &&
        RequiredBy is not null && RequiredBy.All(RuntimeComponentIds.IsKnown) &&
        (ErrorCode is null || PaperProposalResponse.IsReasonCode(ErrorCode));
}

internal sealed record RuntimeComponentUpdateRequest(
    [property: JsonPropertyName("enabled")] bool Enabled,
    [property: JsonPropertyName("expected_version")] long ExpectedVersion,
    [property: JsonPropertyName("actor")] string Actor)
{
    internal static bool IsValidActor(string? actor) =>
        actor is { Length: >= 1 and <= 64 } &&
        actor.All(c => c is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9'
            or '_' or '.' or '@' or '-');
}

public enum RuntimeAdminErrorKind
{
    Unauthorized,
    NotFound,
    Conflict,
    Unprocessable,
    Unavailable,
    UnexpectedStatus,
    ConnectionFailed,
    Timeout,
    InvalidResponse,
}

// Only the validated state needed for a conflict notice, not arbitrary error-body text.
public sealed record RuntimeConflictState(string Id, bool Desired, string Actual, long Version);

public sealed record RuntimeAdminError(
    RuntimeAdminErrorKind Kind,
    int? StatusCode = null,
    string? Code = null,
    IReadOnlyList<string>? Components = null,
    RuntimeConflictState? Current = null,
    bool IsUncertain = false);

public sealed class RuntimeAdminResult<T> where T : class
{
    private RuntimeAdminResult(T? value, RuntimeAdminError? error)
    {
        Value = value;
        Error = error;
    }

    public T? Value { get; }
    public RuntimeAdminError? Error { get; }
    public bool IsSuccess => Error is null;

    internal static RuntimeAdminResult<T> Success(T value) => new(value, null);
    internal static RuntimeAdminResult<T> Failure(RuntimeAdminError error) => new(null, error);
}
