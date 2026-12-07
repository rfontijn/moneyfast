using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.ApiClients;

// Server-side client for the TASK-023 backfill and TASK-024A backtest job routes only.
public sealed partial class BacktestAdminApiClient(
    HttpClient client, IOptions<RuntimeAdminOptions> options, ILogger<BacktestAdminApiClient> logger)
{
    private const string BackfillsPath = "api/v1/admin/candle-backfills";
    private const string BacktestsPath = "api/v1/admin/backtests";
    private const int ListLimit = 20;
    private const int MaxErrorBodyBytes = 8192;
    private const int MaxSuccessBodyBytes = 262144;
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        AllowDuplicateProperties = false,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        Converters = { new UtcTimestampConverter() },
    };

    private enum Feature
    {
        Backfill,
        Backtest,
    }

    public Task<AdminJobResult<CandleBackfillJobResponse[]>> ListBackfillsAsync(CancellationToken cancellationToken) =>
        SendAsync(
            Feature.Backfill, "backfill.list",
            new HttpRequestMessage(HttpMethod.Get, $"{BackfillsPath}?limit={ListLimit}"),
            (CandleBackfillJobResponse[] jobs) => jobs.Length <= 50 && jobs.All(job => job is not null && job.IsValid()),
            isList: true, cancellationToken);

    public Task<AdminJobResult<CandleBackfillJobResponse>> GetBackfillAsync(
        Guid jobId, CancellationToken cancellationToken) =>
        SendAsync(
            Feature.Backfill, "backfill.get",
            new HttpRequestMessage(HttpMethod.Get, $"{BackfillsPath}/{RequireId(jobId)}"),
            (CandleBackfillJobResponse job) => job.IsValid() && job.Id == jobId,
            isList: false, cancellationToken);

    public Task<AdminJobResult<CandleBackfillJobResponse>> StartBackfillAsync(
        Guid jobId, string market, string timeframe, DateTimeOffset start, DateTimeOffset end, string actor,
        CancellationToken cancellationToken)
    {
        if (jobId == Guid.Empty ||
            string.IsNullOrEmpty(market) ||
            !CandleBackfillTimeframes.IsKnown(timeframe) ||
            start.Offset != TimeSpan.Zero || end.Offset != TimeSpan.Zero ||
            !RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            throw new ArgumentException("The backfill request is invalid.");
        }

        return SendAsync(
            Feature.Backfill, "backfill.start",
            new HttpRequestMessage(HttpMethod.Post, BackfillsPath)
            {
                Content = JsonContent.Create(
                    new CandleBackfillCreateRequest(jobId, market, timeframe, start, end, actor), options: JsonOptions),
            },
            (CandleBackfillJobResponse job) => job.IsValid() && job.Id == jobId,
            isList: false, cancellationToken);
    }

    public Task<AdminJobResult<CandleBackfillJobResponse>> CancelBackfillAsync(
        Guid jobId, CancellationToken cancellationToken) =>
        SendAsync(
            Feature.Backfill, "backfill.cancel",
            new HttpRequestMessage(HttpMethod.Post, $"{BackfillsPath}/{RequireId(jobId)}/cancel"),
            (CandleBackfillJobResponse job) => job.IsValid() && job.Id == jobId,
            isList: false, cancellationToken);

    public Task<AdminJobResult<BacktestJobResponse[]>> ListBacktestsAsync(CancellationToken cancellationToken) =>
        SendAsync(
            Feature.Backtest, "backtest.list",
            new HttpRequestMessage(HttpMethod.Get, $"{BacktestsPath}?limit={ListLimit}"),
            (BacktestJobResponse[] jobs) => jobs.Length <= 50 && jobs.All(job => job is not null && job.IsValid()),
            isList: true, cancellationToken);

    public Task<AdminJobResult<BacktestJobDetailResponse>> GetBacktestAsync(
        Guid jobId, CancellationToken cancellationToken) =>
        SendAsync(
            Feature.Backtest, "backtest.get",
            new HttpRequestMessage(HttpMethod.Get, $"{BacktestsPath}/{RequireId(jobId)}"),
            (BacktestJobDetailResponse job) => job.IsValid() && job.Id == jobId,
            isList: false, cancellationToken);

    public Task<AdminJobResult<BacktestJobResponse>> StartBacktestAsync(
        Guid jobId, string market, DateTimeOffset start, DateTimeOffset end,
        string startingCash, string desiredQuantity,
        string priceStep, string quantityStep, string minimumBaseQuantity, string minimumQuoteNotional,
        string takerFeeRate, string spreadFraction, string slippageFraction,
        string actor, CancellationToken cancellationToken)
    {
        var assumptions = new BacktestAssumptionsRequest(
            priceStep, quantityStep, minimumBaseQuantity, minimumQuoteNotional,
            takerFeeRate, spreadFraction, slippageFraction);
        if (jobId == Guid.Empty ||
            string.IsNullOrEmpty(market) ||
            start.Offset != TimeSpan.Zero || end.Offset != TimeSpan.Zero ||
            !DecimalText.IsValidRequestValue(startingCash) ||
            !DecimalText.IsValidRequestValue(desiredQuantity) ||
            !assumptions.Values.All(DecimalText.IsValidRequestValue) ||
            !RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            throw new ArgumentException("The backtest request is invalid.");
        }

        return SendAsync(
            Feature.Backtest, "backtest.start",
            new HttpRequestMessage(HttpMethod.Post, BacktestsPath)
            {
                Content = JsonContent.Create(
                    new BacktestCreateRequest(
                        jobId, market, BacktestFixedInputs.Timeframe, start, end,
                        startingCash, desiredQuantity, assumptions, actor),
                    options: JsonOptions),
            },
            (BacktestJobResponse job) => job.IsValid() && job.Id == jobId,
            isList: false, cancellationToken);
    }

    private static string RequireId(Guid jobId) =>
        jobId == Guid.Empty
            ? throw new ArgumentException("The job ID is invalid.")
            : jobId.ToString("D", CultureInfo.InvariantCulture);

    private async Task<AdminJobResult<T>> SendAsync<T>(
        Feature feature, string operation, HttpRequestMessage request, Func<T, bool> isValid, bool isList,
        CancellationToken cancellationToken)
        where T : class
    {
        using (request)
        using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken))
        {
            deadline.CancelAfter(client.Timeout);
            var started = Stopwatch.GetTimestamp();
            var isMutation = request.Method == HttpMethod.Post;
            // Only a start may answer 202 (new job); 200 is an identical existing job or a read.
            var isStart = isMutation && request.Content is not null;
            int? status = null;

            AdminJobResult<T> Reject(AdminJobError error)
            {
                LogResult(logger, operation, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds,
                    error.Kind.ToString());
                return AdminJobResult<T>.Failure(error);
            }

            try
            {
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", options.Value.BackendToken);
                using var response = await client.SendAsync(
                    request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
                status = (int)response.StatusCode;
                var created = isStart && response.StatusCode == HttpStatusCode.Accepted;
                if (response.StatusCode != HttpStatusCode.OK && !created)
                {
                    var rejection = await ReadErrorAsync(response, feature, isList, deadline.Token, cancellationToken);
                    return Reject(isMutation && !ProvesRejection(rejection)
                        ? rejection with { IsUncertain = true }
                        : rejection);
                }

                var bytes = await ReadJsonAsync(response.Content, MaxSuccessBodyBytes, deadline.Token);
                var value = bytes is { } payload ? JsonSerializer.Deserialize<T>(payload.Span, JsonOptions) : null;
                if (value is null || !isValid(value))
                {
                    return Reject(new(AdminJobErrorKind.InvalidResponse, status, IsUncertain: isMutation));
                }

                LogResult(logger, operation, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds, "None");
                return AdminJobResult<T>.Success(value, created);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                return Reject(new(AdminJobErrorKind.Timeout, status, IsUncertain: isMutation));
            }
            catch (Exception exception) when (exception is HttpRequestException or IOException)
            {
                return Reject(new(AdminJobErrorKind.ConnectionFailed, status, IsUncertain: isMutation));
            }
            catch (JsonException)
            {
                return Reject(new(AdminJobErrorKind.InvalidResponse, status, IsUncertain: isMutation));
            }
        }
    }

    // A mutation is only known to be refused by an explicit backend rejection. Any other status, such as a
    // gateway 502 or a redirect, may follow a stored job or cancellation, so the outcome stays uncertain.
    private static bool ProvesRejection(AdminJobError error) => error.Kind switch
    {
        AdminJobErrorKind.Unauthorized or AdminJobErrorKind.EndpointUnavailable or AdminJobErrorKind.UnknownJob or
            AdminJobErrorKind.Conflict or AdminJobErrorKind.Unprocessable => true,
        AdminJobErrorKind.Unavailable => error.Code is not null,
        _ => false,
    };

    private static async Task<AdminJobError> ReadErrorAsync(
        HttpResponseMessage response, Feature feature, bool isList, CancellationToken deadline,
        CancellationToken caller)
    {
        var status = (int)response.StatusCode;
        var kind = response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => AdminJobErrorKind.Unauthorized,
            HttpStatusCode.NotFound => AdminJobErrorKind.EndpointUnavailable,
            HttpStatusCode.Conflict => AdminJobErrorKind.Conflict,
            HttpStatusCode.UnprocessableEntity => AdminJobErrorKind.Unprocessable,
            HttpStatusCode.ServiceUnavailable => AdminJobErrorKind.Unavailable,
            _ => AdminJobErrorKind.UnexpectedStatus,
        };
        var error = new AdminJobError(kind, status);
        if (kind is AdminJobErrorKind.Unauthorized or AdminJobErrorKind.UnexpectedStatus)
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
                codeNode.ValueKind != JsonValueKind.String)
            {
                return error;
            }

            var code = KnownCode(feature, response.StatusCode, codeNode.GetString());
            // A missing route answers 404 without a code; only a known job lookup reports unknown_job.
            if (kind == AdminJobErrorKind.EndpointUnavailable)
            {
                return code == "unknown_job" && !isList
                    ? error with { Kind = AdminJobErrorKind.UnknownJob, Code = code }
                    : error;
            }

            return error with { Code = code };
        }
        catch (Exception exception) when (exception is JsonException or HttpRequestException or IOException)
        {
            return error;
        }
        catch (OperationCanceledException) when (!caller.IsCancellationRequested)
        {
            // A known rejection stays a rejection even if its optional details time out.
            return error;
        }
    }

    private static string? KnownCode(Feature feature, HttpStatusCode status, string? code) =>
        (feature, status, code) switch
        {
            (_, HttpStatusCode.NotFound, "unknown_job") => code,
            (_, HttpStatusCode.Conflict, "job_id_conflict") => code,
            (Feature.Backfill, HttpStatusCode.Conflict, "backfill_in_progress") => code,
            (Feature.Backtest, HttpStatusCode.Conflict, "backtest_in_progress") => code,
            (_, HttpStatusCode.UnprocessableEntity,
                "invalid_range" or "unaligned_range" or "end_not_finalizable" or "range_too_large" or
                "market_not_allowed" or "instrument_mapping_not_found") => code,
            (Feature.Backtest, HttpStatusCode.UnprocessableEntity,
                "invalid_request" or "unsupported_timeframe" or "warmup_out_of_range" or
                "unsupported_source" or "invalid_backtest_input") => code,
            (Feature.Backfill, HttpStatusCode.ServiceUnavailable, "backfill_store_unavailable") => code,
            (Feature.Backtest, HttpStatusCode.ServiceUnavailable, "store_unavailable" or "report_failed") => code,
            _ => null,
        };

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

    [LoggerMessage(EventId = 1130, Level = LogLevel.Debug,
        Message = "Backtest admin API {Operation} HTTP {StatusCode} in {ElapsedMs:0} ms, result {ErrorKind}")]
    private static partial void LogResult(
        ILogger logger, string operation, int? statusCode, double elapsedMs, string errorKind);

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

        // Requests carry UTC instants as ISO 8601 with a "Z" suffix, independent of server culture or zone.
        public override void Write(Utf8JsonWriter writer, DateTimeOffset value, JsonSerializerOptions options) =>
            writer.WriteStringValue(
                value.UtcDateTime.ToString("yyyy-MM-dd'T'HH:mm:ss.FFFFFFF'Z'", CultureInfo.InvariantCulture));
    }
}
