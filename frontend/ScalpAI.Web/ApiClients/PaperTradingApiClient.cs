using System.Diagnostics;
using System.Net;
using System.Net.Http.Json;
using System.Net.Http.Headers;
using System.Text.Json;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.ApiClients;

public enum PaperApiErrorKind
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

public sealed record PaperApiError(
    PaperApiErrorKind Kind,
    int? StatusCode = null,
    string? Code = null,
    IReadOnlyList<string>? Reasons = null,
    bool IsUncertain = false)
{
    public string Describe() => Kind switch
    {
        PaperApiErrorKind.Unauthorized => "The paper service rejected its server credential (401).",
        PaperApiErrorKind.NotFound => "The requested paper record or stored signal was not found (404).",
        PaperApiErrorKind.Conflict => "The paper request conflicts with the stored intent (409).",
        PaperApiErrorKind.Unprocessable => "The paper service could not accept this request (422).",
        PaperApiErrorKind.Unavailable => "Paper market inputs are temporarily unavailable (503). No approval decision was made.",
        PaperApiErrorKind.UnexpectedStatus => $"The paper service returned HTTP {StatusCode}.",
        PaperApiErrorKind.ConnectionFailed => "The result could not be confirmed because the paper service connection failed.",
        PaperApiErrorKind.Timeout => "The result could not be confirmed because the paper service timed out.",
        PaperApiErrorKind.InvalidResponse => "The paper service returned an invalid response.",
        _ => "The paper request failed.",
    };
}

public sealed class PaperApiResult<T>
    where T : class
{
    private PaperApiResult(T? value, PaperApiError? error, HttpStatusCode? successStatus)
    {
        Value = value;
        Error = error;
        SuccessStatus = successStatus;
    }

    public T? Value { get; }
    public PaperApiError? Error { get; }
    public HttpStatusCode? SuccessStatus { get; }
    public bool IsSuccess => Error is null;

    public static PaperApiResult<T> Success(T value, HttpStatusCode status) => new(value, null, status);
    public static PaperApiResult<T> Failure(PaperApiError error) => new(null, error, null);
}

/// <summary>
/// Authenticated server-to-server paper client. This client is the only frontend component that
/// attaches the Python operator token. It never follows redirects and never retries a mutation.
/// </summary>
public sealed partial class PaperTradingApiClient
{
    private const int MaxErrorBodyBytes = 8192;
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);

    private readonly HttpClient _client;
    private readonly ILogger<PaperTradingApiClient> _logger;

    public PaperTradingApiClient(
        HttpClient client,
        IOptions<PaperTradingOptions> options,
        ILogger<PaperTradingApiClient> logger)
    {
        _client = client;
        _logger = logger;
        _client.DefaultRequestHeaders.Authorization =
            new AuthenticationHeaderValue("Bearer", options.Value.BackendOperatorToken);
    }

    public Task<PaperApiResult<PaperProposalResponse>> GetProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendProposalAsync(
            new HttpRequestMessage(HttpMethod.Get, $"api/v1/paper/proposals/{proposalId:D}"),
            proposalId,
            isMutation: false,
            cancellationToken,
            HttpStatusCode.OK);

    public Task<PaperApiResult<PaperProposalResponse>> CreateProposalAsync(
        Guid proposalId, PaperSignalKey signalKey, CancellationToken cancellationToken)
    {
        var request = new HttpRequestMessage(HttpMethod.Post, "api/v1/paper/proposals")
        {
            Content = JsonContent.Create(
                new CreatePaperProposalRequest(proposalId, signalKey),
                options: JsonOptions),
        };
        return SendProposalAsync(
            request, proposalId, isMutation: true, cancellationToken,
            HttpStatusCode.Created, HttpStatusCode.OK);
    }

    public Task<PaperApiResult<PaperProposalResponse>> ApproveProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendProposalAsync(
            new HttpRequestMessage(HttpMethod.Post, $"api/v1/paper/proposals/{proposalId:D}/approve"),
            proposalId,
            isMutation: true,
            cancellationToken,
            HttpStatusCode.OK);

    public Task<PaperApiResult<PaperProposalResponse>> CancelProposalAsync(
        Guid proposalId, CancellationToken cancellationToken) =>
        SendProposalAsync(
            new HttpRequestMessage(HttpMethod.Post, $"api/v1/paper/proposals/{proposalId:D}/cancel"),
            proposalId,
            isMutation: true,
            cancellationToken,
            HttpStatusCode.OK);

    private async Task<PaperApiResult<PaperProposalResponse>> SendProposalAsync(
        HttpRequestMessage request,
        Guid proposalId,
        bool isMutation,
        CancellationToken cancellationToken,
        params HttpStatusCode[] acceptedStatuses)
    {
        using (request)
        {
            var started = Stopwatch.GetTimestamp();
            try
            {
                using var response = await _client.SendAsync(
                    request, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
                var elapsedMs = Stopwatch.GetElapsedTime(started).TotalMilliseconds;
                var status = response.StatusCode;
                if (!acceptedStatuses.Contains(status))
                {
                    LogStatus(request.Method.Method, (int)status, elapsedMs);
                    return PaperApiResult<PaperProposalResponse>.Failure(
                        await ReadErrorAsync(response, cancellationToken));
                }

                if (!IsJson(response.Content.Headers.ContentType?.MediaType))
                {
                    LogInvalidResponse(request.Method.Method, "UnsupportedContentType");
                    return InvalidResponse(isMutation, uncertain: isMutation);
                }

                await using var stream = await response.Content.ReadAsStreamAsync(cancellationToken);
                var proposal = await JsonSerializer.DeserializeAsync<PaperProposalResponse>(
                    stream, JsonOptions, cancellationToken);
                if (proposal is null || !proposal.IsValid(proposalId))
                {
                    LogInvalidResponse(request.Method.Method, "ContractViolation");
                    return InvalidResponse(isMutation, uncertain: isMutation);
                }

                LogSucceeded(request.Method.Method, (int)status, elapsedMs);
                return PaperApiResult<PaperProposalResponse>.Success(proposal, status);
            }
            catch (HttpRequestException exception)
            {
                LogTransportFailure(request.Method.Method, exception.GetType().Name);
                return PaperApiResult<PaperProposalResponse>.Failure(new(
                    PaperApiErrorKind.ConnectionFailed, IsUncertain: isMutation));
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                LogTimeout(request.Method.Method);
                return PaperApiResult<PaperProposalResponse>.Failure(new(
                    PaperApiErrorKind.Timeout, IsUncertain: isMutation));
            }
            catch (Exception exception) when (exception is JsonException or NotSupportedException or IOException)
            {
                LogInvalidResponse(request.Method.Method, exception.GetType().Name);
                return InvalidResponse(isMutation, uncertain: isMutation);
            }
        }
    }

    private static PaperApiResult<PaperProposalResponse> InvalidResponse(bool isMutation, bool uncertain) =>
        PaperApiResult<PaperProposalResponse>.Failure(new(
            PaperApiErrorKind.InvalidResponse, IsUncertain: isMutation && uncertain));

    private static async Task<PaperApiError> ReadErrorAsync(
        HttpResponseMessage response, CancellationToken cancellationToken)
    {
        string? code = null;
        IReadOnlyList<string>? reasons = null;
        if (IsJson(response.Content.Headers.ContentType?.MediaType) &&
            response.Content.Headers.ContentLength is not > MaxErrorBodyBytes)
        {
            try
            {
                await using var stream = await response.Content.ReadAsStreamAsync(cancellationToken);
                var buffer = new byte[MaxErrorBodyBytes + 1];
                var length = 0;
                int read;
                while (length < buffer.Length &&
                       (read = await stream.ReadAsync(buffer.AsMemory(length), cancellationToken)) > 0)
                {
                    length += read;
                }

                if (length <= MaxErrorBodyBytes)
                {
                    using var document = JsonDocument.Parse(buffer.AsMemory(0, length));
                    if (document.RootElement.ValueKind == JsonValueKind.Object &&
                        document.RootElement.TryGetProperty("detail", out var detail) &&
                        detail.ValueKind == JsonValueKind.Object)
                    {
                        if (detail.TryGetProperty("code", out var codeNode) &&
                            codeNode.ValueKind == JsonValueKind.String &&
                            codeNode.GetString() is { } candidate &&
                            PaperProposalResponse.IsReasonCode(candidate))
                        {
                            code = candidate;
                        }

                        if (detail.TryGetProperty("reasons", out var reasonsNode) &&
                            reasonsNode.ValueKind == JsonValueKind.Array)
                        {
                            var safeReasons = reasonsNode.EnumerateArray()
                                .Where(item => item.ValueKind == JsonValueKind.String)
                                .Select(item => item.GetString())
                                .Where(PaperProposalResponse.IsReasonCode)
                                .Cast<string>()
                                .ToArray();
                            if (safeReasons.Length > 0)
                            {
                                reasons = safeReasons;
                            }
                        }
                    }
                }
            }
            catch (Exception exception) when (
                exception is JsonException or HttpRequestException or IOException or NotSupportedException)
            {
                // Backend error bodies are optional; raw content is never surfaced.
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                // The status code is already known; a timed-out optional error body does not replace it.
            }
        }

        var kind = response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => PaperApiErrorKind.Unauthorized,
            HttpStatusCode.NotFound => PaperApiErrorKind.NotFound,
            HttpStatusCode.Conflict => PaperApiErrorKind.Conflict,
            HttpStatusCode.UnprocessableEntity => PaperApiErrorKind.Unprocessable,
            HttpStatusCode.ServiceUnavailable => PaperApiErrorKind.Unavailable,
            _ => PaperApiErrorKind.UnexpectedStatus,
        };
        return new PaperApiError(kind, (int)response.StatusCode, code, reasons);
    }

    private static bool IsJson(string? mediaType) =>
        mediaType is not null &&
        (mediaType.Equals("application/json", StringComparison.OrdinalIgnoreCase) ||
         mediaType.EndsWith("+json", StringComparison.OrdinalIgnoreCase));

    [LoggerMessage(EventId = 1100, Level = LogLevel.Debug,
        Message = "Paper API {Method} succeeded with HTTP {StatusCode} in {ElapsedMs:0} ms")]
    private partial void LogSucceeded(string method, int statusCode, double elapsedMs);

    [LoggerMessage(EventId = 1101, Level = LogLevel.Warning,
        Message = "Paper API {Method} returned HTTP {StatusCode} in {ElapsedMs:0} ms")]
    private partial void LogStatus(string method, int statusCode, double elapsedMs);

    [LoggerMessage(EventId = 1102, Level = LogLevel.Warning,
        Message = "Paper API {Method} failed to connect ({ErrorType})")]
    private partial void LogTransportFailure(string method, string errorType);

    [LoggerMessage(EventId = 1103, Level = LogLevel.Warning,
        Message = "Paper API {Method} timed out")]
    private partial void LogTimeout(string method);

    [LoggerMessage(EventId = 1104, Level = LogLevel.Warning,
        Message = "Paper API {Method} returned an invalid response ({Reason})")]
    private partial void LogInvalidResponse(string method, string reason);
}
