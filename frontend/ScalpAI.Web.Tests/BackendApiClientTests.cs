using System.Net;
using ScalpAI.Web.ApiClients;

namespace ScalpAI.Web.Tests;

public sealed class BackendApiClientTests
{
    private static readonly Uri BaseUrl = new("http://backend:8000/");

    [Fact]
    public async Task ReturnsTypedLivenessResponse()
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, """{"status":"ok"}""");
        var client = CreateClient(handler);

        var result = await client.GetLivenessAsync(CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal("ok", result.Value!.Status);
        Assert.Equal(new Uri("http://backend:8000/api/v1/health/live"), Assert.Single(handler.RequestUris));
    }

    [Fact]
    public async Task ReturnsTypedReadinessResponse()
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, """{"status":"ok"}""");
        var client = CreateClient(handler);

        var result = await client.GetReadinessAsync(CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(new Uri("http://backend:8000/api/v1/health/ready"), Assert.Single(handler.RequestUris));
    }

    [Fact]
    public async Task ResolvesPathsUnderConfiguredBasePath()
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, """{"status":"ok"}""");
        var client = CreateClient(handler, new Uri("http://gateway/scalpai/"));

        await client.GetReadinessAsync(CancellationToken.None);

        Assert.Equal(new Uri("http://gateway/scalpai/api/v1/health/ready"), Assert.Single(handler.RequestUris));
    }

    [Theory]
    [InlineData(HttpStatusCode.ServiceUnavailable)]
    [InlineData(HttpStatusCode.InternalServerError)]
    [InlineData(HttpStatusCode.NotFound)]
    public async Task MapsNonSuccessStatusToError(HttpStatusCode status)
    {
        using var handler = StubHttpHandler.Json(status, """{"detail":"Database unavailable"}""");
        var logger = new CapturingLogger<BackendApiClient>();
        var client = CreateClient(handler, logger: logger);

        var result = await client.GetReadinessAsync(CancellationToken.None);

        Assert.False(result.IsSuccess);
        Assert.Equal(new BackendApiError(BackendApiErrorKind.UnexpectedStatus, (int)status), result.Error);
        Assert.Contains(logger.Entries, entry => entry.Message.Contains($"HTTP {(int)status}"));
    }

    [Fact]
    public async Task MapsConnectionFailureWithoutLoggingExceptionDetails()
    {
        using var handler = new StubHttpHandler((_, _) => Task.FromException<HttpResponseMessage>(
            new HttpRequestException(HttpRequestError.ConnectionError, "sensitive-host-detail")));
        var logger = new CapturingLogger<BackendApiClient>();
        var client = CreateClient(handler, logger: logger);

        var result = await client.GetLivenessAsync(CancellationToken.None);

        Assert.Equal(BackendApiErrorKind.ConnectionFailed, result.Error!.Kind);
        Assert.Equal("Backend unreachable", result.Error.Describe());
        Assert.NotEmpty(logger.Entries);
        Assert.DoesNotContain(logger.Entries, entry => entry.Message.Contains("sensitive-host-detail"));
    }

    [Fact]
    public async Task MapsHttpClientTimeoutToTimeoutError()
    {
        using var handler = new StubHttpHandler(async (_, token) =>
        {
            await Task.Delay(Timeout.InfiniteTimeSpan, token);
            throw new InvalidOperationException("unreachable");
        });
        var client = CreateClient(handler, timeout: TimeSpan.FromMilliseconds(50));

        var result = await client.GetReadinessAsync(CancellationToken.None);

        Assert.Equal(BackendApiErrorKind.Timeout, result.Error!.Kind);
    }

    [Fact]
    public async Task PropagatesCallerCancellation()
    {
        using var handler = new StubHttpHandler((_, token) => Task.FromCanceled<HttpResponseMessage>(token));
        var client = CreateClient(handler);
        using var cancellation = new CancellationTokenSource();
        await cancellation.CancelAsync();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => client.GetReadinessAsync(cancellation.Token));
    }

    [Theory]
    [InlineData("not json", "application/json")]
    [InlineData("{}", "application/json")]
    [InlineData("null", "application/json")]
    [InlineData("""{"status":"degraded"}""", "application/json")]
    [InlineData("""{"status":"ok"}""", "text/html")]
    public async Task MapsInvalidPayloadToInvalidResponse(string body, string mediaType)
    {
        using var handler = new StubHttpHandler((_, _) => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(body, System.Text.Encoding.UTF8, mediaType),
        }));
        var client = CreateClient(handler);

        var result = await client.GetLivenessAsync(CancellationToken.None);

        Assert.Equal(BackendApiErrorKind.InvalidResponse, result.Error!.Kind);
    }

    private static BackendApiClient CreateClient(
        HttpMessageHandler handler,
        Uri? baseUrl = null,
        TimeSpan? timeout = null,
        CapturingLogger<BackendApiClient>? logger = null) =>
        new(
            new HttpClient(handler, disposeHandler: false)
            {
                BaseAddress = baseUrl ?? BaseUrl,
                Timeout = timeout ?? TimeSpan.FromSeconds(5),
            },
            logger ?? new CapturingLogger<BackendApiClient>());
}
