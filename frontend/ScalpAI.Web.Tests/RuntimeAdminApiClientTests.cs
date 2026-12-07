using System.Net;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Tests;

public sealed class RuntimeAdminApiClientTests
{
    private const string Token = "runtime-admin-test-token-not-a-real-credential";
    private const string Actor = "operator@example.test";
    private const string ComponentId = RuntimeComponentIds.PaperTrading;
    private const string RuntimePath = "/api/v1/admin/runtime";

    [Fact]
    public async Task PutSendsBearerAndExactStrictBodyOnce()
    {
        using var handler = new StubHandler(async (request, cancellationToken) =>
        {
            Assert.Equal(HttpMethod.Put, request.Method);
            Assert.Equal($"{RuntimePath}/components/{ComponentId}", request.RequestUri!.AbsolutePath);
            Assert.Equal("Bearer", request.Headers.Authorization!.Scheme);
            Assert.Equal(Token, request.Headers.Authorization.Parameter);
            using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            Assert.Equal(3, body.RootElement.EnumerateObject().Count());
            Assert.True(body.RootElement.GetProperty("enabled").GetBoolean());
            Assert.Equal(12L, body.RootElement.GetProperty("expected_version").GetInt64());
            Assert.Equal(Actor, body.RootElement.GetProperty("actor").GetString());
            return JsonResponse(HttpStatusCode.OK, Component(ComponentId));
        });
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(ComponentId, result.Value?.Id);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task GetAcceptsAllFiveComponentsAndAnExplicitUtcTimestamp()
    {
        using var handler = new StubHandler((request, _) =>
        {
            Assert.Equal(HttpMethod.Get, request.Method);
            Assert.Equal(RuntimePath, request.RequestUri!.AbsolutePath);
            Assert.Equal(Token, request.Headers.Authorization?.Parameter);
            return Task.FromResult(JsonResponse(HttpStatusCode.OK, Status()));
        });
        using var http = Http(handler);

        var result = await Client(http).GetStatusAsync(CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(5, result.Value!.Components.Count);
        Assert.All(result.Value.Components, item => Assert.Equal(TimeSpan.Zero, item.UpdatedAt!.Value.Offset));
    }

    [Theory]
    [InlineData(HttpStatusCode.Unauthorized, RuntimeAdminErrorKind.Unauthorized, null)]
    [InlineData(HttpStatusCode.NotFound, RuntimeAdminErrorKind.NotFound, "unknown_component")]
    [InlineData(HttpStatusCode.Conflict, RuntimeAdminErrorKind.Conflict, "version_conflict")]
    [InlineData(HttpStatusCode.Conflict, RuntimeAdminErrorKind.Conflict, "prerequisite_disabled")]
    [InlineData(HttpStatusCode.Conflict, RuntimeAdminErrorKind.Conflict, "dependents_enabled")]
    [InlineData(HttpStatusCode.Conflict, RuntimeAdminErrorKind.Conflict, "component_not_allowed")]
    [InlineData(HttpStatusCode.UnprocessableEntity, RuntimeAdminErrorKind.Unprocessable, null)]
    [InlineData(HttpStatusCode.ServiceUnavailable, RuntimeAdminErrorKind.Unavailable, "desired_state_unavailable")]
    public async Task MapsExpectedStatuses(HttpStatusCode status, RuntimeAdminErrorKind kind, string? code)
    {
        using var handler = Respond(status, """{"detail":{"code":""" + JsonSerializer.Serialize(code) + "}}");
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.NotNull(result.Error);
        Assert.Equal(kind, result.Error.Kind);
        Assert.Equal(code, result.Error.Code);
        Assert.False(result.Error.IsUncertain);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task RedirectResponseIsNotFollowedByTheClient()
    {
        using var handler = new StubHandler((_, _) =>
        {
            var response = JsonResponse(HttpStatusCode.TemporaryRedirect, "{}");
            response.Headers.Location = new Uri("https://elsewhere.invalid/runtime");
            return Task.FromResult(response);
        });
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(RuntimeAdminErrorKind.UnexpectedStatus, result.Error!.Kind);
        Assert.Equal(307, result.Error.StatusCode);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task ConflictExposesOnlyKnownComponentIds()
    {
        using var handler = Respond(HttpStatusCode.Conflict,
            """{"detail":{"code":"dependents_enabled","components":["market_scanner","private",17,"market_scanner","signal_persistence"],"message":"private"}}""");
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(new[] { RuntimeComponentIds.MarketScanner, RuntimeComponentIds.SignalPersistence },
            result.Error!.Components);
    }

    [Theory]
    [InlineData(ComponentId, true)]
    [InlineData(RuntimeComponentIds.MarketScanner, false)]
    public async Task ConflictSnapshotMustDescribeTheRequestedComponent(string currentId, bool accepted)
    {
        using var handler = Respond(HttpStatusCode.Conflict,
            """{"detail":{"code":"version_conflict","current":""" + Component(currentId) + "}}");
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal("version_conflict", result.Error!.Code);
        if (accepted)
        {
            Assert.Equal(new RuntimeConflictState(ComponentId, true, "running", 13), result.Error.Current);
        }
        else
        {
            Assert.Null(result.Error.Current);
        }
    }

    [Theory]
    [InlineData("""{"detail":{"code":"backend_private"}}""", false)]
    [InlineData("""{"detail":{"code":"desired_state_unavailable"}}""", false)]
    [InlineData("""{"detail":{"code":"component_not_allowed","code":"version_conflict"}}""", false)]
    [InlineData("""{"detail":{"code":"version_conflict"}}""", true)]
    [InlineData("not-json", false)]
    public async Task UnknownMalformedOrOversizedErrorDetailsAreIgnored(string body, bool oversized)
    {
        using var handler = Respond(HttpStatusCode.Conflict,
            oversized ? body + new string(' ', 8192) : body);
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(RuntimeAdminErrorKind.Conflict, result.Error!.Kind);
        Assert.Null(result.Error.Code);
        Assert.Null(result.Error.Components);
        Assert.Null(result.Error.Current);
    }

    [Theory]
    [InlineData("\"market_scanner\"", "\"unknown_component\"")]
    [InlineData("\"market_scanner\"", "\"paper_trading\"")]
    [InlineData("\"running\"", "\"unexpected\"")]
    [InlineData("\"version\":13", "\"version\":-1")]
    [InlineData("\"version\":13", "\"version\":\"13\"")]
    [InlineData("\"version\":13", "\"version\":13,\"version\":14")]
    [InlineData("\"allowed\":true,", "")]
    [InlineData("\"requires\":[]", "\"requires\":[\"unknown\"]")]
    [InlineData("\"required_by\":[]", "\"required_by\":[null]")]
    [InlineData("10:00:00Z", "10:00:00+01:00")]
    [InlineData("10:00:00Z", "10:00:00")]
    [InlineData("\"error_code\":null", "\"error_code\":\"not a reason code\"")]
    public async Task InvalidSuccessContractsAreRejected(string original, string replacement)
    {
        var body = Status().Replace(original, replacement, StringComparison.Ordinal);
        using var handler = Respond(HttpStatusCode.OK, body);
        using var http = Http(handler);

        var result = await Client(http).GetStatusAsync(CancellationToken.None);

        Assert.Equal(RuntimeAdminErrorKind.InvalidResponse, result.Error!.Kind);
    }

    [Theory]
    [InlineData("disabled")]
    [InlineData("starting")]
    [InlineData("running")]
    [InlineData("stopping")]
    [InlineData("stopped")]
    [InlineData("failed")]
    public async Task ComponentContractAcceptsEachActualState(string state)
    {
        var body = Component(ComponentId).Replace("\"running\"", JsonSerializer.Serialize(state), StringComparison.Ordinal);
        using var handler = Respond(HttpStatusCode.OK, body);
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(state, result.Value?.Actual);
    }

    [Fact]
    public async Task InvalidPutSuccessIsUncertain()
    {
        using var handler = Respond(HttpStatusCode.OK, Component(RuntimeComponentIds.MarketScanner));
        using var http = Http(handler);

        var result = await Put(Client(http));

        Assert.Equal(RuntimeAdminErrorKind.InvalidResponse, result.Error!.Kind);
        Assert.True(result.Error.IsUncertain);
    }

    [Fact]
    public async Task PutConnectionFailureIsUncertainAndLogsOnlyFixedMetadata()
    {
        var logger = new RecordingLogger();
        const string privateText = "private transport details";
        using var handler = new StubHandler((_, _) => throw new HttpRequestException(privateText));
        using var http = Http(handler);

        var result = await Put(Client(http, logger));

        Assert.Equal(RuntimeAdminErrorKind.ConnectionFailed, result.Error!.Kind);
        Assert.True(result.Error.IsUncertain);
        Assert.Equal(1, handler.CallCount);
        var log = Assert.Single(logger.Messages);
        Assert.Contains("PUT", log);
        Assert.Contains("ConnectionFailed", log);
        Assert.DoesNotContain(Token, log);
        Assert.DoesNotContain(Actor, log);
        Assert.DoesNotContain(privateText, log);
    }

    [Fact]
    public async Task LogsDoNotIncludeErrorBodiesOrAuth()
    {
        var logger = new RecordingLogger();
        using var handler = Respond(HttpStatusCode.Conflict, """{"detail":{"code":"private_payload"}}""");
        using var http = Http(handler);

        await Put(Client(http, logger));

        var log = Assert.Single(logger.Messages);
        Assert.Contains("409", log);
        Assert.DoesNotContain("private_payload", log);
        Assert.DoesNotContain(Token, log);
        Assert.DoesNotContain(Actor, log);
    }

    [Fact]
    public async Task DeadlineCoversThePutResponseBodyWithoutRetry()
    {
        var stream = new BlockingBody();
        using var handler = new StubHandler((_, _) =>
        {
            var response = new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(stream) };
            response.Content.Headers.ContentType = new("application/json");
            return Task.FromResult(response);
        });
        using var http = Http(handler);
        http.Timeout = TimeSpan.FromSeconds(1);

        var result = await Put(Client(http)).WaitAsync(TimeSpan.FromSeconds(5));

        Assert.True(stream.ReadStarted);
        Assert.Equal(RuntimeAdminErrorKind.Timeout, result.Error!.Kind);
        Assert.True(result.Error.IsUncertain);
        Assert.Equal(1, handler.CallCount);
    }

    private static Task<RuntimeAdminResult<RuntimeComponentResponse>> Put(RuntimeAdminApiClient client) =>
        client.SetComponentAsync(ComponentId, true, 12, Actor, CancellationToken.None);

    private static HttpClient Http(HttpMessageHandler handler) =>
        new(handler, disposeHandler: false) { BaseAddress = new Uri("https://runtime.invalid/") };

    private static RuntimeAdminApiClient Client(HttpClient http, ILogger<RuntimeAdminApiClient>? logger = null) =>
        new(http, Options.Create(new RuntimeAdminOptions { Enabled = true, BackendToken = Token }),
            logger ?? NullLogger<RuntimeAdminApiClient>.Instance);

    private static StubHandler Respond(HttpStatusCode status, string body) =>
        new((_, _) => Task.FromResult(JsonResponse(status, body)));

    private static HttpResponseMessage JsonResponse(HttpStatusCode status, string body) =>
        new(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };

    private static string Component(string id) =>
        $$"""
        {"id":"{{id}}","allowed":true,"desired":true,"actual":"running","requires":[],"required_by":[],
        "version":13,"updated_at":"2026-01-05T10:00:00Z","updated_by":"operator@example.test","error_code":null}
        """;

    private static string Status() =>
        """{"desired_state_available":true,"components":[""" +
        string.Join(',', new[]
        {
            RuntimeComponentIds.PaperTrading, RuntimeComponentIds.MarketScanner, RuntimeComponentIds.MarketDataStream,
            RuntimeComponentIds.CandleAggregation, RuntimeComponentIds.SignalPersistence,
        }.Select(Component)) + "]}";

    private sealed class StubHandler(
        Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> reply) : HttpMessageHandler
    {
        public int CallCount { get; private set; }

        protected override Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            CallCount++;
            return reply(request, cancellationToken);
        }
    }

    private sealed class RecordingLogger : ILogger<RuntimeAdminApiClient>
    {
        public List<string> Messages { get; } = [];

        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public bool IsEnabled(LogLevel logLevel) => true;

        public void Log<TState>(LogLevel logLevel, EventId eventId, TState state,
            Exception? exception, Func<TState, Exception?, string> formatter)
        {
            Assert.Null(exception);
            Messages.Add(formatter(state, exception));
        }
    }

    private sealed class BlockingBody : Stream
    {
        public bool ReadStarted { get; private set; }
        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }

        public override async ValueTask<int> ReadAsync(
            Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            ReadStarted = true;
            await Task.Delay(Timeout.Infinite, cancellationToken);
            return 0;
        }

        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void Flush() => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }
}
