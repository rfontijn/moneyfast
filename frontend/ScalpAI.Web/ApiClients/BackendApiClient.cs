using System.Diagnostics;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.ApiClients;

/// <summary>
/// Typed client for the Python backend. All transport and protocol failures are converted into
/// <see cref="BackendApiError"/> values here so callers never handle raw HTTP exceptions.
/// Caller cancellation is propagated.
/// </summary>
public sealed partial class BackendApiClient(HttpClient client, ILogger<BackendApiClient> logger)
{
    public const string LivenessPath = "api/v1/health/live";
    public const string ReadinessPath = "api/v1/health/ready";
    public const string LatestSignalsPath = "api/v1/signals/latest";

    /// <summary>Scanner unavailability codes the backend returns with HTTP 503 (TASK-013).</summary>
    public static readonly IReadOnlySet<string> ScannerUnavailableCodes =
        new HashSet<string>(StringComparer.Ordinal) { "scanner_disabled", "no_scan_available", "last_scan_failed" };

    private const int MaxErrorBodyBytes = 4096;

    public Task<BackendApiResult<HealthStatusResponse>> GetLivenessAsync(CancellationToken cancellationToken) =>
        GetHealthAsync(LivenessPath, cancellationToken);

    /// <summary>
    /// Latest advisory signals. A known scanner 503 reason is kept in <see cref="BackendApiError.Code"/>;
    /// malformed JSON or a response violating the contract is an error, never an empty list.
    /// </summary>
    public async Task<BackendApiResult<LatestSignalsResponse>> GetLatestSignalsAsync(CancellationToken cancellationToken)
    {
        var result = await GetAsync<LatestSignalsResponse>(
            LatestSignalsPath, cancellationToken, readServiceUnavailableCode: true);
        if (result.Value is { } value && !value.IsValid())
        {
            LogInvalidResponse(LatestSignalsPath, "ContractViolation");
            return BackendApiResult<LatestSignalsResponse>.Failure(new(BackendApiErrorKind.InvalidResponse));
        }

        return result;
    }

    public Task<BackendApiResult<HealthStatusResponse>> GetReadinessAsync(CancellationToken cancellationToken) =>
        GetHealthAsync(ReadinessPath, cancellationToken);

    private async Task<BackendApiResult<HealthStatusResponse>> GetHealthAsync(
        string path, CancellationToken cancellationToken)
    {
        var result = await GetAsync<HealthStatusResponse>(path, cancellationToken);
        if (result.Value is { IsOk: false })
        {
            LogInvalidResponse(path, "UnexpectedHealthStatus");
            return BackendApiResult<HealthStatusResponse>.Failure(new(BackendApiErrorKind.InvalidResponse));
        }

        return result;
    }

    private async Task<BackendApiResult<T>> GetAsync<T>(
        string path, CancellationToken cancellationToken, bool readServiceUnavailableCode = false)
        where T : class
    {
        var started = Stopwatch.GetTimestamp();
        try
        {
            using var response = await client.GetAsync(path, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
            var statusCode = (int)response.StatusCode;
            if (!response.IsSuccessStatusCode)
            {
                LogUnexpectedStatus(path, statusCode, Stopwatch.GetElapsedTime(started).TotalMilliseconds);
                var code = readServiceUnavailableCode && response.StatusCode == HttpStatusCode.ServiceUnavailable
                    ? await ReadScannerCodeAsync(response, cancellationToken)
                    : null;
                return BackendApiResult<T>.Failure(new(BackendApiErrorKind.UnexpectedStatus, statusCode, code));
            }

            if (!IsJson(response.Content.Headers.ContentType?.MediaType))
            {
                LogInvalidResponse(path, "UnsupportedContentType");
                return BackendApiResult<T>.Failure(new(BackendApiErrorKind.InvalidResponse));
            }

            var value = await response.Content.ReadFromJsonAsync<T>(cancellationToken);
            if (value is null)
            {
                LogInvalidResponse(path, "EmptyBody");
                return BackendApiResult<T>.Failure(new(BackendApiErrorKind.InvalidResponse));
            }

            LogRequestSucceeded(path, statusCode, Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            return BackendApiResult<T>.Success(value);
        }
        catch (HttpRequestException exception)
        {
            // Only the exception type is logged; messages can contain internal host details.
            LogConnectionFailed(path, exception.GetType().Name, exception.HttpRequestError);
            return BackendApiResult<T>.Failure(new(BackendApiErrorKind.ConnectionFailed));
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            LogTimeout(path, Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            return BackendApiResult<T>.Failure(new(BackendApiErrorKind.Timeout));
        }
        catch (Exception exception) when (exception is JsonException or NotSupportedException)
        {
            LogInvalidResponse(path, exception.GetType().Name);
            return BackendApiResult<T>.Failure(new(BackendApiErrorKind.InvalidResponse));
        }
    }

    /// <summary>
    /// Reads <c>{"detail":{"code":...}}</c> from a bounded 503 body and keeps the code only when it is a
    /// known scanner code, so arbitrary backend text never reaches the UI.
    /// </summary>
    private static async Task<string?> ReadScannerCodeAsync(HttpResponseMessage response, CancellationToken cancellationToken)
    {
        if (!IsJson(response.Content.Headers.ContentType?.MediaType) ||
            response.Content.Headers.ContentLength is > MaxErrorBodyBytes)
        {
            return null;
        }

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

            if (length > MaxErrorBodyBytes)
            {
                return null;
            }

            using var document = JsonDocument.Parse(buffer.AsMemory(0, length));
            return document.RootElement is { ValueKind: JsonValueKind.Object } root &&
                   root.TryGetProperty("detail", out var detail) && detail.ValueKind == JsonValueKind.Object &&
                   detail.TryGetProperty("code", out var code) && code.ValueKind == JsonValueKind.String &&
                   code.GetString() is { } value && ScannerUnavailableCodes.Contains(value)
                ? value
                : null;
        }
        catch (Exception exception) when (exception is JsonException or HttpRequestException or IOException)
        {
            return null;
        }
    }

    private static bool IsJson(string? mediaType) =>
        mediaType is not null &&
        (mediaType.Equals("application/json", StringComparison.OrdinalIgnoreCase) ||
         mediaType.EndsWith("+json", StringComparison.OrdinalIgnoreCase));

    [LoggerMessage(EventId = 1000, Level = LogLevel.Debug,
        Message = "Backend request {Path} succeeded with HTTP {StatusCode} in {ElapsedMs:0} ms")]
    private partial void LogRequestSucceeded(string path, int statusCode, double elapsedMs);

    [LoggerMessage(EventId = 1001, Level = LogLevel.Warning,
        Message = "Backend request {Path} returned HTTP {StatusCode} in {ElapsedMs:0} ms")]
    private partial void LogUnexpectedStatus(string path, int statusCode, double elapsedMs);

    [LoggerMessage(EventId = 1002, Level = LogLevel.Warning,
        Message = "Backend request {Path} failed to connect ({ErrorType}, {HttpRequestError})")]
    private partial void LogConnectionFailed(string path, string errorType, HttpRequestError httpRequestError);

    [LoggerMessage(EventId = 1003, Level = LogLevel.Warning,
        Message = "Backend request {Path} timed out after {ElapsedMs:0} ms")]
    private partial void LogTimeout(string path, double elapsedMs);

    [LoggerMessage(EventId = 1004, Level = LogLevel.Warning,
        Message = "Backend request {Path} returned an invalid response ({Reason})")]
    private partial void LogInvalidResponse(string path, string reason);
}
