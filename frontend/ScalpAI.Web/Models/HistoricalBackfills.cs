using System.Text.Json.Serialization;

namespace ScalpAI.Web.Models;

public static class CandleBackfillTimeframes
{
    // The timeframes accepted by the TASK-023 backfill contract.
    public static readonly IReadOnlyList<string> All = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"];

    public static bool IsKnown(string? value) => value is not null && All.Contains(value, StringComparer.Ordinal);
}

public static class CandleBackfillStatuses
{
    public const string Queued = "queued";
    public const string Running = "running";
    public const string Succeeded = "succeeded";
    public const string Failed = "failed";
    public const string Cancelled = "cancelled";

    public static bool IsKnown(string? value) => value is Queued or Running or Succeeded or Failed or Cancelled;

    public static bool IsActive(string? value) => value is Queued or Running;
}

public static class CandleBackfillErrorCodes
{
    // The fixed job error codes stored by the TASK-023 backend; any other value is an invalid response.
    public static readonly IReadOnlyList<string> All =
    [
        "rate_limited", "timeout", "connection_failed", "interval_rejected", "invalid_response",
        "unexpected_page_size", "no_progress", "store_unavailable", "internal_error", "interrupted",
    ];

    public static bool IsKnown(string? value) => value is not null && All.Contains(value, StringComparer.Ordinal);
}

internal sealed record CandleBackfillCreateRequest(
    [property: JsonPropertyName("job_id")] Guid JobId,
    [property: JsonPropertyName("market")] string Market,
    [property: JsonPropertyName("timeframe")] string Timeframe,
    [property: JsonPropertyName("start")] DateTimeOffset Start,
    [property: JsonPropertyName("end")] DateTimeOffset End,
    [property: JsonPropertyName("actor")] string Actor);

public sealed class CandleBackfillJobResponse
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

    [JsonPropertyName("cursor")]
    public required DateTimeOffset Cursor { get; init; }

    [JsonPropertyName("fetched_count")]
    public required long FetchedCount { get; init; }

    [JsonPropertyName("inserted_count")]
    public required long InsertedCount { get; init; }

    [JsonPropertyName("duplicate_count")]
    public required long DuplicateCount { get; init; }

    [JsonPropertyName("rejected_count")]
    public required long RejectedCount { get; init; }

    [JsonPropertyName("out_of_window_count")]
    public required long OutOfWindowCount { get; init; }

    [JsonPropertyName("error_code")]
    public required string? ErrorCode { get; init; }

    [JsonPropertyName("requested_by")]
    public required string RequestedBy { get; init; }

    [JsonPropertyName("created_at")]
    public required DateTimeOffset CreatedAt { get; init; }

    [JsonPropertyName("started_at")]
    public required DateTimeOffset? StartedAt { get; init; }

    [JsonPropertyName("finished_at")]
    public required DateTimeOffset? FinishedAt { get; init; }

    [JsonPropertyName("expected_intervals")]
    public required long ExpectedIntervals { get; init; }

    [JsonPropertyName("processed_intervals")]
    public required long ProcessedIntervals { get; init; }

    internal bool IsValid() =>
        Id != Guid.Empty &&
        AdminJobValues.IsMarket(Market) &&
        CandleBackfillTimeframes.IsKnown(Timeframe) &&
        AdminJobValues.IsCode(Source) &&
        AdminJobValues.IsUtc(RangeStart) && AdminJobValues.IsUtc(RangeEnd) && RangeStart < RangeEnd &&
        CandleBackfillStatuses.IsKnown(Status) &&
        AdminJobValues.IsUtc(Cursor) &&
        FetchedCount >= 0 && InsertedCount >= 0 && DuplicateCount >= 0 &&
        RejectedCount >= 0 && OutOfWindowCount >= 0 &&
        (ErrorCode is null || CandleBackfillErrorCodes.IsKnown(ErrorCode)) &&
        RuntimeComponentUpdateRequest.IsValidActor(RequestedBy) &&
        AdminJobValues.IsUtc(CreatedAt) && AdminJobValues.IsUtc(StartedAt) && AdminJobValues.IsUtc(FinishedAt) &&
        ExpectedIntervals >= 0 && ProcessedIntervals >= 0;
}
