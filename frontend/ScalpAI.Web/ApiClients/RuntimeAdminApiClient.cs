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

public sealed partial class RuntimeAdminApiClient(
    HttpClient client, IOptions<RuntimeAdminOptions> options, ILogger<RuntimeAdminApiClient> logger)
{
    private const string RuntimePath = "api/v1/admin/runtime";
    private const int MaxErrorBodyBytes = 8192;
    private const int MaxSuccessBodyBytes = 32768;
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        AllowDuplicateProperties = false,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        Converters = { new UtcTimestampConverter() },
    };

    public Task<RuntimeAdminResult<RuntimeStatusResponse>> GetStatusAsync(CancellationToken cancellationToken) =>
        SendAsync(
            new HttpRequestMessage(HttpMethod.Get, RuntimePath),
            (RuntimeStatusResponse status) => status.IsValid(),
            expectedId: null,
            cancellationToken);

    public Task<RuntimeAdminResult<RuntimeComponentResponse>> SetComponentAsync(
        string componentId, bool enabled, long expectedVersion, string actor, CancellationToken cancellationToken)
    {
        if (!RuntimeComponentIds.IsKnown(componentId) ||
            expectedVersion < 0 ||
            !RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            throw new ArgumentException("The runtime component update is invalid.");
        }

        return SendAsync(
            new HttpRequestMessage(HttpMethod.Put, $"{RuntimePath}/components/{componentId}")
            {
                Content = JsonContent.Create(
                    new RuntimeComponentUpdateRequest(enabled, expectedVersion, actor), options: JsonOptions),
            },
            (RuntimeComponentResponse state) => state.IsValid() && state.Id == componentId,
            componentId,
            cancellationToken);
    }

    private async Task<RuntimeAdminResult<T>> SendAsync<T>(
        HttpRequestMessage request, Func<T, bool> isValid, string? expectedId, CancellationToken cancellationToken)
        where T : class
    {
        using (request)
        using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken))
        {
            deadline.CancelAfter(client.Timeout);
            var started = Stopwatch.GetTimestamp();
            var method = request.Method.Method;
            var isMutation = request.Method == HttpMethod.Put;
            int? status = null;

            RuntimeAdminResult<T> Reject(RuntimeAdminError error)
            {
                LogResult(logger, method, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds,
                    error.Kind.ToString());
                return RuntimeAdminResult<T>.Failure(error);
            }

            try
            {
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", options.Value.BackendToken);
                using var response = await client.SendAsync(
                    request, HttpCompletionOption.ResponseHeadersRead, deadline.Token);
                status = (int)response.StatusCode;
                if (response.StatusCode != HttpStatusCode.OK)
                {
                    return Reject(await ReadErrorAsync(response, expectedId, deadline.Token, cancellationToken));
                }

                var bytes = await ReadJsonAsync(response.Content, MaxSuccessBodyBytes, deadline.Token);
                var value = bytes is { } payload ? JsonSerializer.Deserialize<T>(payload.Span, JsonOptions) : null;
                if (value is null || !isValid(value))
                {
                    return Reject(new(RuntimeAdminErrorKind.InvalidResponse, status, IsUncertain: isMutation));
                }

                LogResult(logger, method, status, Stopwatch.GetElapsedTime(started).TotalMilliseconds, "None");
                return RuntimeAdminResult<T>.Success(value);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                return Reject(new(RuntimeAdminErrorKind.Timeout, status, IsUncertain: isMutation));
            }
            catch (Exception exception) when (exception is HttpRequestException or IOException)
            {
                return Reject(new(RuntimeAdminErrorKind.ConnectionFailed, status, IsUncertain: isMutation));
            }
            catch (JsonException)
            {
                return Reject(new(RuntimeAdminErrorKind.InvalidResponse, status, IsUncertain: isMutation));
            }
        }
    }

    private static async Task<RuntimeAdminError> ReadErrorAsync(
        HttpResponseMessage response, string? expectedId, CancellationToken deadline, CancellationToken caller)
    {
        var status = (int)response.StatusCode;
        var kind = response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => RuntimeAdminErrorKind.Unauthorized,
            HttpStatusCode.NotFound => RuntimeAdminErrorKind.NotFound,
            HttpStatusCode.Conflict => RuntimeAdminErrorKind.Conflict,
            HttpStatusCode.UnprocessableEntity => RuntimeAdminErrorKind.Unprocessable,
            HttpStatusCode.ServiceUnavailable => RuntimeAdminErrorKind.Unavailable,
            _ => RuntimeAdminErrorKind.UnexpectedStatus,
        };
        var error = new RuntimeAdminError(kind, status);
        if (kind is not (RuntimeAdminErrorKind.NotFound or RuntimeAdminErrorKind.Conflict or
                         RuntimeAdminErrorKind.Unavailable))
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

            var code = (kind, codeNode.GetString()) switch
            {
                (RuntimeAdminErrorKind.NotFound, "unknown_component") => "unknown_component",
                (RuntimeAdminErrorKind.Conflict, "version_conflict") => "version_conflict",
                (RuntimeAdminErrorKind.Conflict, "prerequisite_disabled") => "prerequisite_disabled",
                (RuntimeAdminErrorKind.Conflict, "dependents_enabled") => "dependents_enabled",
                (RuntimeAdminErrorKind.Conflict, "component_not_allowed") => "component_not_allowed",
                (RuntimeAdminErrorKind.Unavailable, "desired_state_unavailable") => "desired_state_unavailable",
                _ => null,
            };

            var components = code is "prerequisite_disabled" or "dependents_enabled" &&
                             detail.TryGetProperty("components", out var list) &&
                             list.ValueKind == JsonValueKind.Array
                ? list.EnumerateArray()
                    .Where(item => item.ValueKind == JsonValueKind.String)
                    .Select(item => item.GetString())
                    .OfType<string>()
                    .Where(RuntimeComponentIds.IsKnown)
                    .Distinct(StringComparer.Ordinal)
                    .ToArray()
                : null;
            var current = code == "version_conflict" && expectedId is not null
                ? ReadConflictState(detail, expectedId)
                : null;
            return error with { Code = code, Components = components, Current = current };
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

    private static RuntimeConflictState? ReadConflictState(JsonElement detail, string expectedId)
    {
        try
        {
            if (detail.TryGetProperty("current", out var current) &&
                current.Deserialize<RuntimeComponentResponse>(JsonOptions) is { } state &&
                state.IsValid() && state.Id == expectedId)
            {
                return new(state.Id, state.Desired, state.Actual, state.Version);
            }
        }
        catch (JsonException)
        {
            // The conflict code is useful even if the optional snapshot is malformed.
        }

        return null;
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

    [LoggerMessage(EventId = 1120, Level = LogLevel.Debug,
        Message = "Runtime admin API {Method} HTTP {StatusCode} in {ElapsedMs:0} ms, result {ErrorKind}")]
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
