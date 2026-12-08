using System.Text.Json.Serialization;

namespace ScalpAI.Web.Models;

// Contracts of the Python live operator API (TASK-025E1/025F1). Decimal values stay strings:
// .NET displays them exactly as the backend reported them and never calculates with them.

public sealed record CreateLiveProposalRequest(
    [property: JsonPropertyName("proposal_id")] Guid ProposalId,
    [property: JsonPropertyName("signal_key")] PaperSignalKey SignalKey);

public sealed record LiveReasonRequest([property: JsonPropertyName("reason")] string Reason)
{
    public const int MaxLength = 256;

    public static string? Normalize(string? reason) =>
        reason?.Trim() is { Length: > 0 and <= MaxLength } trimmed && !trimmed.Any(char.IsControl)
            ? trimmed
            : null;
}

/// <summary>A response without a body (HTTP 204).</summary>
public sealed class LiveNoContent
{
    public static readonly LiveNoContent Instance = new();
}

public sealed class LiveStateResponse
{
    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("block_reasons")]
    public required IReadOnlyList<string> BlockReasons { get; init; }

    [JsonPropertyName("cap_quote")]
    public required string? CapQuote { get; init; }

    [JsonPropertyName("submission_open")]
    public required bool SubmissionOpen { get; init; }

    public bool IsValid() =>
        LiveTradingStatuses.All.Contains(Status, StringComparer.Ordinal) &&
        BlockReasons is not null && BlockReasons.All(LiveIncidentKinds.IsKnown) &&
        (Status == LiveTradingStatuses.Blocked || BlockReasons.Count == 0) &&
        (CapQuote is null || SignalDto.IsDecimal(CapQuote));
}

public static class LiveTradingStatuses
{
    public const string Disabled = "disabled";
    public const string Armed = "armed";
    public const string Blocked = "blocked";

    public static readonly string[] All = [Disabled, Armed, Blocked];
}

public sealed class LiveProposalResponse
{
    [JsonPropertyName("proposal_id")]
    public required Guid ProposalId { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("market")]
    public required string Market { get; init; }

    [JsonPropertyName("amount")]
    public required string Amount { get; init; }

    [JsonPropertyName("limit_price")]
    public required string LimitPrice { get; init; }

    [JsonPropertyName("max_total_cost")]
    public required string MaxTotalCost { get; init; }

    [JsonPropertyName("stop_trigger")]
    public required string StopTrigger { get; init; }

    [JsonPropertyName("trigger_reference")]
    public required string TriggerReference { get; init; }

    [JsonPropertyName("take_profit")]
    public required string TakeProfit { get; init; }

    [JsonPropertyName("max_taker_fee_rate")]
    public required string MaxTakerFeeRate { get; init; }

    [JsonPropertyName("estimated_entry_fill")]
    public required string? EstimatedEntryFill { get; init; }

    [JsonPropertyName("estimated_stop_fill")]
    public required string? EstimatedStopFill { get; init; }

    [JsonPropertyName("estimated_risk")]
    public required string? EstimatedRisk { get; init; }

    [JsonPropertyName("estimated_reward")]
    public required string? EstimatedReward { get; init; }

    [JsonPropertyName("reward_risk_ratio")]
    public required string? RewardRiskRatio { get; init; }

    [JsonPropertyName("risk_evaluated_at")]
    public required DateTimeOffset RiskEvaluatedAt { get; init; }

    [JsonPropertyName("created_at")]
    public required DateTimeOffset CreatedAt { get; init; }

    [JsonPropertyName("expires_at")]
    public required DateTimeOffset ExpiresAt { get; init; }

    [JsonPropertyName("entry_id")]
    public required Guid? EntryId { get; init; }

    public bool IsPending => Status == LiveProposalStatuses.Pending;

    public bool IsValid(Guid? expectedId = null) =>
        (expectedId is null || ProposalId == expectedId) &&
        LiveProposalStatuses.All.Contains(Status, StringComparer.Ordinal) &&
        LiveMarkets.IsValid(Market) &&
        new[] { Amount, LimitPrice, MaxTotalCost, StopTrigger, TakeProfit, MaxTakerFeeRate }
            .All(SignalDto.IsDecimal) &&
        new[] { EstimatedEntryFill, EstimatedStopFill, EstimatedRisk, EstimatedReward, RewardRiskRatio }
            .All(value => value is null || SignalDto.IsDecimal(value)) &&
        LiveTriggerReferences.All.Contains(TriggerReference, StringComparer.Ordinal) &&
        RiskEvaluatedAt <= CreatedAt && CreatedAt < ExpiresAt &&
        (Status == LiveProposalStatuses.Approved) == EntryId.HasValue;
}

public static class LiveProposalStatuses
{
    public const string Pending = "pending";
    public const string Approved = "approved";
    public const string Cancelled = "cancelled";
    // A pending proposal past its expiry, derived by the backend; it can no longer be approved.
    public const string Expired = "expired";

    public static readonly string[] All = [Pending, Approved, Cancelled, Expired];
}

public static class LiveTriggerReferences
{
    public static readonly string[] All = ["last_trade", "best_bid", "best_ask", "mid_price"];
}

public static class LiveMarkets
{
    public static bool IsValid(string? market) =>
        market is { Length: >= 5 and <= 24 } &&
        market.EndsWith("-EUR", StringComparison.Ordinal) &&
        market[..^4].All(character => character is >= 'A' and <= 'Z' or >= '0' and <= '9');
}

public sealed class LiveSubmissionResponse
{
    [JsonPropertyName("outcome")]
    public required string Outcome { get; init; }

    [JsonPropertyName("order_id")]
    public required Guid? OrderId { get; init; }

    [JsonPropertyName("problems")]
    public required IReadOnlyList<string> Problems { get; init; }

    public bool IsValid() =>
        LiveSubmissionOutcomes.All.Contains(Outcome, StringComparer.Ordinal) &&
        Problems is not null && Problems.All(PaperProposalResponse.IsReasonCode);
}

public static class LiveSubmissionOutcomes
{
    public const string Submitted = "submitted";
    public const string Rejected = "rejected";
    public const string Unknown = "unknown";
    public const string NotReady = "not_ready";
    public const string NotProtectable = "not_protectable";

    public static readonly string[] All = [Submitted, Rejected, Unknown, NotReady, NotProtectable];
}

public sealed class LiveApprovalResponse
{
    [JsonPropertyName("proposal")]
    public required LiveProposalResponse Proposal { get; init; }

    [JsonPropertyName("submission")]
    public required LiveSubmissionResponse Submission { get; init; }

    public bool IsValid(Guid proposalId) =>
        Proposal is not null && Proposal.IsValid(proposalId) &&
        Submission is not null && Submission.IsValid();
}

public sealed class LiveStopResponse
{
    [JsonPropertyName("order_id")]
    public required Guid OrderId { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("exchange_status")]
    public required string? ExchangeStatus { get; init; }

    [JsonPropertyName("amount")]
    public required string Amount { get; init; }

    [JsonPropertyName("trigger_price")]
    public required string? TriggerPrice { get; init; }

    public bool IsValid() =>
        LiveOrderStatuses.All.Contains(Status, StringComparer.Ordinal) &&
        (ExchangeStatus is null || LiveOrderStatuses.Exchange.Contains(ExchangeStatus, StringComparer.Ordinal)) &&
        SignalDto.IsDecimal(Amount) &&
        (TriggerPrice is null || SignalDto.IsDecimal(TriggerPrice));
}

public static class LiveOrderStatuses
{
    public static readonly string[] All =
    [
        "prepared", "submitting", "unknown", "open", "partially_filled", "filled", "canceled", "expired",
        "rejected", "released",
    ];

    public static readonly string[] Exchange =
        ["new", "awaiting_trigger", "partially_filled", "filled", "canceled", "expired"];
}

public sealed class LivePositionResponse
{
    [JsonPropertyName("entry_id")]
    public required Guid EntryId { get; init; }

    [JsonPropertyName("market")]
    public required string Market { get; init; }

    [JsonPropertyName("status")]
    public required string Status { get; init; }

    [JsonPropertyName("net_base")]
    public required string NetBase { get; init; }

    [JsonPropertyName("cost_quote")]
    public required string CostQuote { get; init; }

    [JsonPropertyName("protected_base")]
    public required string ProtectedBase { get; init; }

    [JsonPropertyName("entry_status")]
    public required string EntryStatus { get; init; }

    [JsonPropertyName("entry_exchange_status")]
    public required string? EntryExchangeStatus { get; init; }

    [JsonPropertyName("opened_at")]
    public required DateTimeOffset OpenedAt { get; init; }

    [JsonPropertyName("approved_at")]
    public required DateTimeOffset? ApprovedAt { get; init; }

    [JsonPropertyName("stop_trigger")]
    public required string? StopTrigger { get; init; }

    [JsonPropertyName("take_profit")]
    public required string? TakeProfit { get; init; }

    [JsonPropertyName("protection_deadline")]
    public required DateTimeOffset? ProtectionDeadline { get; init; }

    [JsonPropertyName("stop")]
    public required LiveStopResponse? Stop { get; init; }

    [JsonPropertyName("protection_overdue")]
    public required bool ProtectionOverdue { get; init; }

    public bool IsValid() =>
        LiveMarkets.IsValid(Market) &&
        LivePositionStatuses.All.Contains(Status, StringComparer.Ordinal) &&
        SignalDto.IsDecimal(NetBase) && SignalDto.IsDecimal(CostQuote) && SignalDto.IsDecimal(ProtectedBase) &&
        LiveOrderStatuses.All.Contains(EntryStatus, StringComparer.Ordinal) &&
        (EntryExchangeStatus is null ||
         LiveOrderStatuses.Exchange.Contains(EntryExchangeStatus, StringComparer.Ordinal)) &&
        (StopTrigger is null || SignalDto.IsDecimal(StopTrigger)) &&
        (TakeProfit is null || SignalDto.IsDecimal(TakeProfit)) &&
        (Stop is null || Stop.IsValid());
}

public static class LivePositionStatuses
{
    public const string Open = "open";
    public const string Closed = "closed";
    public const string NeedsReview = "needs_review";

    public static readonly string[] All = [Open, Closed, NeedsReview];
}

public sealed class LiveIncidentResponse
{
    [JsonPropertyName("id")]
    public required Guid Id { get; init; }

    [JsonPropertyName("kind")]
    public required string Kind { get; init; }

    [JsonPropertyName("order_id")]
    public required Guid? OrderId { get; init; }

    [JsonPropertyName("fill_id")]
    public required string? FillId { get; init; }

    [JsonPropertyName("description")]
    public required string Description { get; init; }

    [JsonPropertyName("opened_at")]
    public required DateTimeOffset OpenedAt { get; init; }

    [JsonPropertyName("resolved_at")]
    public required DateTimeOffset? ResolvedAt { get; init; }

    [JsonPropertyName("resolution_reason")]
    public required string? ResolutionReason { get; init; }

    public bool IsOpen => ResolvedAt is null;

    // Only an unknown submission can be released manually, after checking Bitvavo (B-08).
    public bool CanReleaseOrder => IsOpen && Kind == LiveIncidentKinds.UnknownSubmit && OrderId.HasValue;

    public bool IsValid() =>
        LiveIncidentKinds.IsKnown(Kind) &&
        Description is { Length: > 0 and <= 1024 } &&
        (FillId is null || FillId.Length <= 128) &&
        (ResolvedAt is null) == (ResolutionReason is null) &&
        (ResolvedAt is null || ResolvedAt >= OpenedAt);
}

public static class LiveIncidentKinds
{
    public const string UnknownSubmit = "unknown_submit";

    public static readonly string[] All =
    [
        UnknownSubmit, "order_conflict", "fill_conflict", "fee_currency", "order_totals", "entry_terms",
        "position_balance", "protection", "allocation",
    ];

    public static bool IsKnown(string? kind) => kind is not null && All.Contains(kind, StringComparer.Ordinal);
}
