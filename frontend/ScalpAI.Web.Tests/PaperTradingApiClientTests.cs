using System.Net;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Tests;

public sealed class PaperTradingApiClientTests
{
    private static readonly Guid ProposalId = Guid.Parse("00000000-0000-4000-8000-000000000019");
    private static readonly Guid InstrumentId = Guid.Parse("00000000-0000-4000-8000-000000000001");
    private const string OperatorToken = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";

    [Theory]
    [InlineData(HttpStatusCode.Created)]
    [InlineData(HttpStatusCode.OK)]
    public async Task CreateSendsOnlyTheExactSignalKeyAndAcceptsNewOrExistingIntent(HttpStatusCode status)
    {
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(status, PendingProposalJson())));
        var client = CreateClient(handler);

        var key = new PaperSignalKey(
            InstrumentId, "bitvavo", "1m", "2026-01-05T10:00:00.123456Z", "ema_trend_rsi", "1.0.0");
        var result = await client.CreateProposalAsync(ProposalId, key, CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(status, result.SuccessStatus);
        Assert.Equal("100.0000000000000000001", result.Value!.Quantity);
        var request = Assert.Single(handler.Requests);
        Assert.Equal(HttpMethod.Post, request.Method);
        Assert.Equal("/api/v1/paper/proposals", request.Uri.AbsolutePath);
        Assert.Equal("Bearer", request.AuthorizationScheme);
        Assert.Equal(OperatorToken, request.AuthorizationParameter);
        using var body = JsonDocument.Parse(request.Body!);
        Assert.Equal(2, body.RootElement.EnumerateObject().Count());
        Assert.Equal(ProposalId, body.RootElement.GetProperty("proposal_id").GetGuid());
        var signalKey = body.RootElement.GetProperty("signal_key");
        Assert.Equal(
            new[]
            {
                "instrument_id", "source", "timeframe", "candle_open_time", "strategy_id", "strategy_version",
            },
            signalKey.EnumerateObject().Select(property => property.Name));
        Assert.Equal("2026-01-05T10:00:00.123456Z", signalKey.GetProperty("candle_open_time").GetString());
    }

    [Fact]
    public async Task ApproveAndCancelAreBodylessPostRequests()
    {
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(HttpStatusCode.OK, PendingProposalJson())));
        var client = CreateClient(handler);

        var approved = await client.ApproveProposalAsync(ProposalId, CancellationToken.None);
        var cancelled = await client.CancelProposalAsync(ProposalId, CancellationToken.None);

        Assert.True(approved.IsSuccess);
        Assert.True(cancelled.IsSuccess);
        Assert.Collection(handler.Requests,
            request =>
            {
                Assert.Equal(HttpMethod.Post, request.Method);
                Assert.Equal($"/api/v1/paper/proposals/{ProposalId:D}/approve", request.Uri.AbsolutePath);
                Assert.Null(request.Body);
            },
            request =>
            {
                Assert.Equal(HttpMethod.Post, request.Method);
                Assert.Equal($"/api/v1/paper/proposals/{ProposalId:D}/cancel", request.Uri.AbsolutePath);
                Assert.Null(request.Body);
            });
    }

    [Fact]
    public async Task FilledResponseKeepsBackendDecimalStringsAndSimulatedCostsVerbatim()
    {
        var payload = PendingProposalJson()
            .Replace("\"status\":\"pending\"", "\"status\":\"filled\"", StringComparison.Ordinal)
            .Replace(
                "\"updated_at\":\"2026-01-05T10:00:00Z\"",
                "\"updated_at\":\"2026-01-05T10:02:00Z\"",
                StringComparison.Ordinal)
            .Replace("\"reasons\":[]", "\"reasons\":[]," +
                "\"fill\":{\"mode\":\"paper\",\"side\":\"buy\"," +
                "\"proposal_id\":\"00000000-0000-4000-8000-000000000019\"," +
                "\"instrument_id\":\"00000000-0000-4000-8000-000000000001\"," +
                "\"source\":\"bitvavo\",\"quote_asset\":\"EUR\"," +
                "\"filled_at\":\"2026-01-05T10:02:00Z\"," +
                "\"quantity\":\"100.0000000000000000001\",\"price\":\"11.230000000000000001\"," +
                "\"fee_rate\":\"0.0025\",\"notional\":\"1123.0000000000000000123\"," +
                "\"fee\":\"2.80750000000000000003075\",\"total_cost\":\"1125.80750000000000001233075\"}",
                StringComparison.Ordinal);
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(HttpStatusCode.OK, payload)));

        var result = await CreateClient(handler).GetProposalAsync(ProposalId, CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal("filled", result.Value!.Status);
        Assert.Equal("1123.0000000000000000123", result.Value.Fill!.Notional);
        Assert.Equal("2.80750000000000000003075", result.Value.Fill.Fee);
        Assert.Equal("1125.80750000000000001233075", result.Value.Fill.TotalCost);
    }

    [Theory]
    [InlineData(HttpStatusCode.Unauthorized, PaperApiErrorKind.Unauthorized)]
    [InlineData(HttpStatusCode.NotFound, PaperApiErrorKind.NotFound)]
    [InlineData(HttpStatusCode.Conflict, PaperApiErrorKind.Conflict)]
    [InlineData(HttpStatusCode.UnprocessableEntity, PaperApiErrorKind.Unprocessable)]
    [InlineData(HttpStatusCode.ServiceUnavailable, PaperApiErrorKind.Unavailable)]
    public async Task KeepsDistinctBackendStatusesWithoutExposingRawBodies(
        HttpStatusCode status, PaperApiErrorKind expected)
    {
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(status, """{"detail":"sensitive internal backend text"}""")));

        var result = await CreateClient(handler).GetProposalAsync(ProposalId, CancellationToken.None);

        Assert.False(result.IsSuccess);
        Assert.Equal(expected, result.Error!.Kind);
        Assert.Null(result.Error.Code);
        Assert.Null(result.Error.Reasons);
    }

    [Fact]
    public async Task CreateRejectionKeepsOnlyBackendReasonCodes()
    {
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(HttpStatusCode.UnprocessableEntity,
                """{"detail":{"code":"creation_rejected","reasons":["risk_limit"]}}""")));

        var result = await CreateClient(handler).CreateProposalAsync(
            ProposalId,
            new PaperSignalKey(InstrumentId, "bitvavo", "1m", "2026-01-05T10:00:00.000000Z", "strategy", "1"),
            CancellationToken.None);

        Assert.Equal("creation_rejected", result.Error!.Code);
        Assert.Equal(new[] { "risk_limit" }, result.Error.Reasons);
        Assert.Equal(PaperApiErrorKind.Unprocessable, result.Error.Kind);
    }

    [Fact]
    public async Task InvalidMutationSuccessIsMarkedUncertain()
    {
        var invalid = PendingProposalJson().Replace(
            "\"reference_entry_price\":\"10.0000000000000000001\"",
            "\"reference_entry_price\":10.0",
            StringComparison.Ordinal);
        using var handler = new RecordingHandler((_, _) =>
            Task.FromResult(JsonResponse(HttpStatusCode.OK, invalid)));

        var result = await CreateClient(handler).CreateProposalAsync(
            ProposalId,
            new PaperSignalKey(InstrumentId, "bitvavo", "1m", "2026-01-05T10:00:00.000000Z", "strategy", "1"),
            CancellationToken.None);

        Assert.Equal(PaperApiErrorKind.InvalidResponse, result.Error!.Kind);
        Assert.True(result.Error.IsUncertain);
    }

    private static string PendingProposalJson() => $$"""
        {
          "proposal_id":"{{ProposalId:D}}","status":"pending",
          "instrument_id":"{{InstrumentId:D}}","source":"bitvavo","quote_asset":"EUR",
          "reference_entry_price":"10.0000000000000000001",
          "estimated_entry_fill":"10.1000000000000000001",
          "estimated_stop_fill":"9.0000000000000000001",
          "estimated_target_fill":"12.3000000000000000001",
          "quantity":"100.0000000000000000001",
          "stop_loss":"9.5","take_profit":"12.5",
          "created_at":"2026-01-05T10:00:00Z","updated_at":"2026-01-05T10:00:00Z",
          "quote_observed_at":"2026-01-05T09:59:59.123456Z","reasons":[]
        }
        """;

    private static HttpResponseMessage JsonResponse(HttpStatusCode status, string body) =>
        new(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };

    private static PaperTradingApiClient CreateClient(RecordingHandler handler) =>
        new(
            new HttpClient(handler, disposeHandler: false)
            {
                BaseAddress = new Uri("https://backend.test/"),
                Timeout = TimeSpan.FromSeconds(5),
            },
            Options.Create(new PaperTradingOptions { BackendOperatorToken = OperatorToken }),
            new CapturingLogger<PaperTradingApiClient>());

    private sealed class RecordingHandler(
        Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> send) : HttpMessageHandler
    {
        public List<RecordedRequest> Requests { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var body = request.Content is null
                ? null
                : await request.Content.ReadAsStringAsync(cancellationToken);
            Requests.Add(new RecordedRequest(
                request.Method,
                request.RequestUri!,
                body,
                request.Headers.Authorization?.Scheme,
                request.Headers.Authorization?.Parameter));
            return await send(request, cancellationToken);
        }
    }

    private sealed record RecordedRequest(
        HttpMethod Method,
        Uri Uri,
        string? Body,
        string? AuthorizationScheme,
        string? AuthorizationParameter);
}
