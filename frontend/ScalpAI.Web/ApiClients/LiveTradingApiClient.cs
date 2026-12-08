using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.ApiClients;

public enum LiveApiErrorKind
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

/// <param name="Code">A known backend refusal code; never raw body text.</param>
/// <param name="Reasons">Known creation-rejection reason codes only.</param>
/// <param name="IsUncertain">A mutation whose outcome is not known; read the state before acting again.</param>
public sealed record LiveApiError(
    LiveApiErrorKind Kind,
    int? StatusCode = null,
    string? Code = null,
    IReadOnlyList<string>? Reasons = null,
    bool IsUncertain = false);

public sealed class LiveApiResult<T>
    where T : class
{
    private LiveApiResult(T? value, LiveApiError? error, HttpStatusCode? status)
    {
        Value = value;
        Error = error;
        SuccessStatus = status;
    }

    public T? Value { get; }
    public LiveApiError? Error { get; }
    public HttpStatusCode? SuccessStatus { get; }
    public bool IsSuccess => Error is null;

    public static LiveApiResult<T> Success(T value, HttpStatusCode status) => new(value, null, status);
    public static LiveApiResult<T> Failure(LiveApiError error) => new(null, error, null);
}

/// <summary>
/// Server-to-server client of the Python live operator API. It is the only component that attaches
/// the live operator token. It never follows redirects and never retries; every mutation is a single
/// explicit request, and a mutation whose outcome is unknown is reported as uncertain.
/// </summary>
public sealed partial class LiveTradingApiClient(
    HttpClient client, IOptions<LiveTradingOptions> options, ILogger<LiveTradingApiClient> logger)
{
    private const string Root = "api/v1/live";
    private const int MaxErrorBodyBytes = 8192;
    private const int MaxSuccessBodyBytes = 1_048_576;

    private static readonly string[] KnownCodes =
    [
        "not_found", "proposal_conflict", "proposal_not_pending", "proposal_expired", "market_not_enabled",
        "live_submission_closed", "live_refused", "market_inputs_unavailable", "creation_rejected",
        "body_not_allowed",
    ];

    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        AllowDuplicateProperties = false,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        Converters = { new UtcTimestampConverter() },
    };

    public Task<LiveApiResult<LiveStateResponse>> GetStateAsync(CancellationToken cancellationToken) =>
        SendAsync<LiveStateResponse>(Get($"{Root}/state"), state => state.IsValid(), cancellationToken);

    public Task<LiveApiResult<LiveStateResponse>> ArmAsync(CancellationToken cancellationToken) =>
        SendAsync<LiveStateResponse>(Post($"{Root}/arm"), state => state.IsValid(), cancellationToken);

    /// <summary>Emergency stop: no new entries. The backend never cancels, sells or removes the stop.</summary>
    public Task<LiveApiResult<LiveStateResponse>> DisableAsync(CancellationToken cancellationToken) =>
        SendAsync<LiveStateResponse>(Post($"{Root}/disable"), state => state.IsValid(), cancellationToken);

    public Task<LiveApiResult<List<LiveProposalResponse>>> ListProposalsAsync(
        bool pendingOnly, CancellationToken cancellationToken) =>
        SendAsync<List<LiveProposalResponse>>(
            Get($"{Root}/proposals?pending_only={(pendingOnly ? "true" : "false")}"),
            items => items.All(item => item is not null && item.IsValid()),
            cancellationToken);

    public Task<LiveApiResult<LiveProposalResponse>> GetProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendAsync<LiveProposalResponse>(
            Get($"{Root}/proposals/{proposalId:D}"), proposal => proposal.IsValid(proposalId), cancellationToken);

    public Task<LiveApiResult<LiveProposalResponse>> CreateProposalAsync(
        Guid proposalId, PaperSignalKey signalKey, CancellationToken cancellationToken)
    {
        var request = new HttpRequestMessage(HttpMethod.Post, $"{Root}/proposals")
        {
            Content = JsonContent.Create(new CreateLiveProposalRequest(proposalId, signalKey), options: JsonOptions),
        };
        return SendAsync<LiveProposalResponse>(
            request, proposal => proposal.IsValid(proposalId), cancellationToken,
            HttpStatusCode.Created, HttpStatusCode.OK);
    }

    /// <summary>Approve one pending proposal; the backend submits its single FOK entry at most once.</summary>
    public Task<LiveApiResult<LiveApprovalResponse>> ApproveProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendAsync<LiveApprovalResponse>(
            Post($"{Root}/proposals/{proposalId:D}/approve"), approval => approval.IsValid(proposalId),
            cancellationToken);

    public Task<LiveApiResult<LiveProposalResponse>> CancelProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendAsync<LiveProposalResponse>(
            Post($"{Root}/proposals/{proposalId:D}/cancel"), proposal => proposal.IsValid(proposalId),
            cancellationToken);

    public Task<LiveApiResult<List<LivePositionResponse>>> ListPositionsAsync(
        bool openOnly, CancellationToken cancellationToken) =>
        SendAsync<List<LivePositionResponse>>(
            Get($"{Root}/positions?open_only={(openOnly ? "true" : "false")}"),
            items => items.All(item => item is not null && item.IsValid()),
            cancellationToken);

    public Task<LiveApiResult<List<LiveIncidentResponse>>> ListIncidentsAsync(
        bool openOnly, CancellationToken cancellationToken) =>
        SendAsync<List<LiveIncidentResponse>>(
            Get($"{Root}/incidents?open_only={(openOnly ? "true" : "false")}"),
            items => items.All(item => item is not null && item.IsValid() && (!openOnly || item.IsOpen)),
            cancellationToken);

    public Task<LiveApiResult<LiveNoContent>> ResolveIncidentAsync(
        Guid incidentId, string reason, CancellationToken cancellationToken) =>
        SendWithReasonAsync($"{Root}/incidents/{incidentId:D}/resolve", reason, cancellationToken);

    /// <summary>Release an unknown order after the operator checked Bitvavo order history and balance.</summary>
    public Task<LiveApiResult<LiveNoContent>> ReleaseUnknownOrderAsync(
        Guid orderId, string reason, CancellationToken cancellationToken) =>
        SendWithReasonAsync($"{Root}/orders/{orderId:D}/release-unknown", reason, cancellationToken);

    private Task<LiveApiResult<LiveNoContent>> SendWithReasonAsync(
        string path, string reason, CancellationToken cancellationToken)
    {
        var normalized = LiveReasonRequest.Normalize(reason)
            ?? throw new ArgumentException("The reason must be 1-256 characters without control characters.");
        var request = new HttpRequestMessage(HttpMethod.Post, path)
        {
            Content = JsonContent.Create(new LiveReasonRequest(normalized), options: JsonOptions),
        };
        return SendAsync<LiveNoContent>(request, _ => true, cancellationToken, HttpStatusCode.NoContent);
    }

    private static HttpRequestMessage Get(string path) => new(HttpMethod.Get, path);

    // Commands without input carry no body; the backend refuses one.
    private static HttpRequestMessage Post(string path) => new(HttpMethod.Post, path);

    private async Task<LiveApiResult<T>> SendAsync<T>(
        HttpRequestMessage request,
        Func<T, bool> isValid,
        CancellationToken cancellationToken,
        params HttpStatusCode[] accepted)
        where T : class
    {
        if (accepted.Length == 0)
        {
            accepted = [HttpStatusCode.OK];
        }

        using (request)
        using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken))
        {
            deadline.CancelAfter(client.Timeout);
            var started = Stopwatch.GetTimestamp();
            var method = request.Method.Method;
            var isMutation = request.Method != HttpMethod.Get;
            int? status = null;

            LiveApiResult<T> Reject(LiveApiError error)
            {
                LogResult(logger, method, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds,
                    error.Kind.ToString());
                return LiveApiResult<T>.Failure(error);
            }

            try
            {
                request.Headers.Authorization =
                    new AuthenticationHeaderValue("Bearer", options.Value.BackendOperatorToken);
                using var response = await client.SendAsync(
                    request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
                status = (int)response.StatusCode;
                if (!accepted.Contains(response.StatusCode))
                {
                    return Reject(await ReadErrorAsync(response, deadline.Token, cancellationToken));
                }

                T? value;
                if (typeof(T) == typeof(LiveNoContent))
                {
                    value = (T)(object)LiveNoContent.Instance;
                }
                else
                {
                    var bytes = await ReadJsonAsync(response.Content, MaxSuccessBodyBytes, deadline.Token);
                    value = bytes is { } payload ? JsonSerializer.Deserialize<T>(payload.Span, JsonOptions) : null;
                }

                if (value is null || !isValid(value))
                {
                    return Reject(new(LiveApiErrorKind.InvalidResponse, status, IsUncertain: isMutation));
                }

                LogResult(logger, method, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds, "None");
                return LiveApiResult<T>.Success(value, response.StatusCode);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                return Reject(new(LiveApiErrorKind.Timeout, status, IsUncertain: isMutation));
            }
            catch (Exception exception) when (exception is HttpRequestException or IOException)
            {
                return Reject(new(LiveApiErrorKind.ConnectionFailed, status, IsUncertain: isMutation));
            }
            catch (Exception exception) when (exception is JsonException or NotSupportedException)
            {
                return Reject(new(LiveApiErrorKind.InvalidResponse, status, IsUncertain: isMutation));
            }
        }
    }

    private static async Task<LiveApiError> ReadErrorAsync(
        HttpResponseMessage response, CancellationToken deadline, CancellationToken caller)
    {
        var status = (int)response.StatusCode;
        var kind = response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => LiveApiErrorKind.Unauthorized,
            HttpStatusCode.NotFound => LiveApiErrorKind.NotFound,
            HttpStatusCode.Conflict => LiveApiErrorKind.Conflict,
            HttpStatusCode.UnprocessableEntity => LiveApiErrorKind.Unprocessable,
            HttpStatusCode.ServiceUnavailable => LiveApiErrorKind.Unavailable,
            _ => LiveApiErrorKind.UnexpectedStatus,
        };
        var error = new LiveApiError(kind, status);
        if (kind is LiveApiErrorKind.Unauthorized or LiveApiErrorKind.UnexpectedStatus)
        {
            return error;
        }

        try
        {
            var body = await ReadJsonAsync(response.Content, MaxErrorBodyBytes, deadline);
            if (body is not { } bytes)
            {
                return error;
            }

            using var document = JsonDocument.Parse(bytes, new JsonDocumentOptions { AllowDuplicateProperties = false });
            if (document.RootElement.ValueKind != JsonValueKind.Object ||
                !document.RootElement.TryGetProperty("detail", out var detail) ||
                detail.ValueKind != JsonValueKind.Object ||
                !detail.TryGetProperty("code", out var codeNode) ||
                codeNode.ValueKind != JsonValueKind.String ||
                codeNode.GetString() is not { } code ||
                !KnownCodes.Contains(code, StringComparer.Ordinal))
            {
                return error;
            }

            // The free-text reason of a ``live_refused`` is never read; only known codes are surfaced.
            IReadOnlyList<string>? reasons = null;
            if (code == "creation_rejected" &&
                detail.TryGetProperty("reasons", out var list) &&
                list.ValueKind == JsonValueKind.Array)
            {
                reasons = list.EnumerateArray()
                    .Where(item => item.ValueKind == JsonValueKind.String)
                    .Select(item => item.GetString())
                    .Where(PaperProposalResponse.IsReasonCode)
                    .Cast<string>()
                    .Distinct(StringComparer.Ordinal)
                    .ToArray();
            }

            return error with { Code = code, Reasons = reasons };
        }
        catch (Exception exception) when (exception is JsonException or HttpRequestException or IOException)
        {
            return error;
        }
        catch (OperationCanceledException) when (!caller.IsCancellationRequested)
        {
            // A known refusal stays a refusal even if its optional details time out.
            return error;
        }
    }

    private static async Task<ReadOnlyMemory<byte>?> ReadJsonAsync(
        HttpContent content, int limit, CancellationToken cancellationToken)
    {
        var mediaType = content.Headers.ContentType?.MediaType;
        if (mediaType is null ||
            (!mediaType.Equals("application/json", StringComparison.OrdinalIgnoreCase) &&
             !mediaType.EndsWith("+json", StringComparison.OrdinalIgnoreCase)) ||
            content.Headers.ContentLength > limit)
        {
            return null;
        }

        await using var stream = await content.ReadAsStreamAsync(cancellationToken);
        var buffer = new byte[limit + 1];
        var length = 0;
        while (length < buffer.Length)
        {
            var read = await stream.ReadAsync(buffer.AsMemory(length), cancellationToken);
            if (read == 0)
            {
                return buffer.AsMemory(0, length);
            }

            length += read;
        }

        return null;
    }

    [LoggerMessage(EventId = 1140, Level = LogLevel.Information,
        Message = "Live API {Method} HTTP {StatusCode} in {ElapsedMs:0} ms, result {ErrorKind}")]
    private static partial void LogResult(
        ILogger logger, string method, int? statusCode, double elapsedMs, string errorKind);

    private sealed class UtcTimestampConverter : JsonConverter<DateTimeOffset>
    {
        public override DateTimeOffset Read(
            ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
        {
            if (reader.TokenType == JsonTokenType.String &&
                reader.GetString() is { } text &&
                (text.EndsWith('Z') || text.EndsWith("+00:00", StringComparison.Ordinal)) &&
                reader.TryGetDateTimeOffset(out var timestamp) && timestamp.Offset == TimeSpan.Zero)
            {
                return timestamp;
            }

            throw new JsonException("Expected a timestamp with an explicit UTC offset.");
        }

        public override void Write(Utf8JsonWriter writer, DateTimeOffset value, JsonSerializerOptions options) =>
            writer.WriteStringValue(value);
    }
}
