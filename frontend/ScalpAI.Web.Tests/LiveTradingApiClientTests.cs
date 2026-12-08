using System.Net;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Tests;

public sealed class LiveTradingApiClientTests
{
    private const string Token = "live-operator-test-token-not-a-real-credential-0123456789";
    private static readonly Guid ProposalId = Guid.Parse("00000000-0000-4000-8000-0000000000a1");

    [Fact]
    public async Task ReadsSendTheLiveBearerAndAcceptTheExactContract()
    {
        var paths = new List<string>();
        using var handler = new StubHttpHandler((request, _) =>
        {
            Assert.Equal(HttpMethod.Get, request.Method);
            Assert.Equal("Bearer", request.Headers.Authorization!.Scheme);
            Assert.Equal(Token, request.Headers.Authorization.Parameter);
            paths.Add(request.RequestUri!.PathAndQuery);
            var body = request.RequestUri.AbsolutePath switch
            {
                "/api/v1/live/state" => LiveFixtures.State("blocked", false, "\"unknown_submit\""),
                "/api/v1/live/proposals" => $"[{LiveFixtures.Proposal(ProposalId)}]",
                "/api/v1/live/positions" => $"[{LiveFixtures.Position(overdue: true, withStop: false)}]",
                "/api/v1/live/incidents" => $"[{LiveFixtures.Incident(Guid.NewGuid(), orderId: Guid.NewGuid())}]",
                _ => LiveFixtures.Proposal(ProposalId),
            };
            return Task.FromResult(StubHttpHandler.JsonResponse(HttpStatusCode.OK, body));
        });
        using var http = Http(handler);
        var client = Client(http);

        var state = await client.GetStateAsync(CancellationToken.None);
        var proposals = await client.ListProposalsAsync(pendingOnly: true, CancellationToken.None);
        var positions = await client.ListPositionsAsync(openOnly: true, CancellationToken.None);
        var incidents = await client.ListIncidentsAsync(openOnly: true, CancellationToken.None);
        var proposal = await client.GetProposalAsync(ProposalId, CancellationToken.None);

        Assert.Equal(("blocked", false), (state.Value!.Status, state.Value.SubmissionOpen));
        Assert.Equal(["unknown_submit"], state.Value.BlockReasons);
        // Decimal strings are preserved exactly, including precision beyond System.Decimal.
        Assert.Equal("99.0000000000000000001", Assert.Single(proposals.Value!).EstimatedEntryFill);
        var position = Assert.Single(positions.Value!);
        Assert.True(position.ProtectionOverdue);
        Assert.Null(position.Stop);
        Assert.True(Assert.Single(incidents.Value!).CanReleaseOrder);
        Assert.Equal(ProposalId, proposal.Value!.ProposalId);
        Assert.Equal(
            [
                "/api/v1/live/state", "/api/v1/live/proposals?pending_only=true",
                "/api/v1/live/positions?open_only=true", "/api/v1/live/incidents?open_only=true",
                $"/api/v1/live/proposals/{ProposalId}",
            ],
            paths);
    }

    [Fact]
    public async Task CommandsWithoutInputSendNoBodyAndExactlyOneRequest()
    {
        var requests = new List<(HttpMethod Method, string Path, bool HasBody)>();
        using var handler = new StubHttpHandler((request, _) =>
        {
            requests.Add((request.Method, request.RequestUri!.AbsolutePath, request.Content is not null));
            var body = request.RequestUri.AbsolutePath.EndsWith("/approve", StringComparison.Ordinal)
                ? LiveFixtures.Approval(ProposalId)
                : request.RequestUri.AbsolutePath.EndsWith("/cancel", StringComparison.Ordinal)
                    ? LiveFixtures.Proposal(ProposalId, "cancelled")
                    : LiveFixtures.State("disabled");
            return Task.FromResult(StubHttpHandler.JsonResponse(HttpStatusCode.OK, body));
        });
        using var http = Http(handler);
        var client = Client(http);

        Assert.True((await client.DisableAsync(CancellationToken.None)).IsSuccess);
        Assert.True((await client.ArmAsync(CancellationToken.None)).IsSuccess);
        var approval = await client.ApproveProposalAsync(ProposalId, CancellationToken.None);
        Assert.True((await client.CancelProposalAsync(ProposalId, CancellationToken.None)).IsSuccess);

        Assert.Equal("submitted", approval.Value!.Submission.Outcome);
        Assert.Equal(
            [
                (HttpMethod.Post, "/api/v1/live/disable", false),
                (HttpMethod.Post, "/api/v1/live/arm", false),
                (HttpMethod.Post, $"/api/v1/live/proposals/{ProposalId}/approve", false),
                (HttpMethod.Post, $"/api/v1/live/proposals/{ProposalId}/cancel", false),
            ],
            requests);
    }

    [Theory]
    [InlineData(HttpStatusCode.Created)]
    [InlineData(HttpStatusCode.OK)]
    public async Task CreateSendsOnlyTheIntentIdAndTheFullSignalKey(HttpStatusCode status)
    {
        var key = new PaperSignalKey(
            Guid.Parse("00000000-0000-4000-8000-000000000001"), "bitvavo", "1m",
            "2026-01-05T10:00:00.123456Z", "ema_trend_rsi", "1.0.0");
        using var handler = new StubHttpHandler(async (request, cancellationToken) =>
        {
            Assert.Equal("/api/v1/live/proposals", request.RequestUri!.AbsolutePath);
            using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            Assert.Equal(["proposal_id", "signal_key"], body.RootElement.EnumerateObject().Select(item => item.Name));
            Assert.Equal(ProposalId.ToString("D"), body.RootElement.GetProperty("proposal_id").GetString());
            var signal = body.RootElement.GetProperty("signal_key");
            Assert.Equal(6, signal.EnumerateObject().Count());
            Assert.Equal("2026-01-05T10:00:00.123456Z", signal.GetProperty("candle_open_time").GetString());
            return StubHttpHandler.JsonResponse(status, LiveFixtures.Proposal(ProposalId));
        });
        using var http = Http(handler);

        var result = await Client(http).CreateProposalAsync(ProposalId, key, CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(status, result.SuccessStatus);
    }

    [Fact]
    public async Task ReasonCommandsSendTheTrimmedReasonAndAcceptNoContent()
    {
        var bodies = new List<string>();
        using var handler = new StubHttpHandler(async (request, cancellationToken) =>
        {
            bodies.Add(request.RequestUri!.AbsolutePath + " " + await request.Content!.ReadAsStringAsync(cancellationToken));
            return new HttpResponseMessage(HttpStatusCode.NoContent);
        });
        using var http = Http(handler);
        var client = Client(http);
        var id = Guid.Parse("00000000-0000-4000-8000-0000000000c1");

        Assert.True((await client.ResolveIncidentAsync(id, "  Checked Bitvavo  ", CancellationToken.None)).IsSuccess);
        Assert.True((await client.ReleaseUnknownOrderAsync(id, "Not on Bitvavo", CancellationToken.None)).IsSuccess);
        await Assert.ThrowsAsync<ArgumentException>(() =>
            client.ResolveIncidentAsync(id, "   ", CancellationToken.None));
        await Assert.ThrowsAsync<ArgumentException>(() =>
            client.ResolveIncidentAsync(id, new string('x', 257), CancellationToken.None));

        Assert.Equal(
            [
                $"/api/v1/live/incidents/{id}/resolve {{\"reason\":\"Checked Bitvavo\"}}",
                $"/api/v1/live/orders/{id}/release-unknown {{\"reason\":\"Not on Bitvavo\"}}",
            ],
            bodies);
    }

    [Theory]
    [InlineData(HttpStatusCode.Unauthorized, """{"detail":"Operator authentication required"}""", LiveApiErrorKind.Unauthorized, null)]
    [InlineData(HttpStatusCode.NotFound, """{"detail":{"code":"not_found"}}""", LiveApiErrorKind.NotFound, "not_found")]
    [InlineData(HttpStatusCode.Conflict, """{"detail":{"code":"live_submission_closed"}}""", LiveApiErrorKind.Conflict, "live_submission_closed")]
    [InlineData(HttpStatusCode.Conflict, """{"detail":{"code":"proposal_expired"}}""", LiveApiErrorKind.Conflict, "proposal_expired")]
    [InlineData(HttpStatusCode.Conflict, """{"detail":{"code":"live_refused","reason":"secret internal detail"}}""", LiveApiErrorKind.Conflict, "live_refused")]
    [InlineData(HttpStatusCode.Conflict, """{"detail":{"code":"<script>"}}""", LiveApiErrorKind.Conflict, null)]
    [InlineData(HttpStatusCode.ServiceUnavailable, """{"detail":{"code":"market_inputs_unavailable"}}""", LiveApiErrorKind.Unavailable, "market_inputs_unavailable")]
    [InlineData(HttpStatusCode.InternalServerError, "Internal Server Error", LiveApiErrorKind.UnexpectedStatus, null)]
    public async Task RefusalsKeepOnlyKnownCodesAndAreCertain(
        HttpStatusCode status, string body, LiveApiErrorKind kind, string? code)
    {
        using var handler = new StubHttpHandler((_, _) => Task.FromResult(StubHttpHandler.JsonResponse(status, body)));
        using var http = Http(handler);

        var result = await Client(http).ApproveProposalAsync(ProposalId, CancellationToken.None);

        Assert.Equal(kind, result.Error!.Kind);
        Assert.Equal(code, result.Error.Code);
        Assert.False(result.Error.IsUncertain);
        Assert.DoesNotContain("secret", result.Error.ToString(), StringComparison.Ordinal);
    }

    [Fact]
    public async Task CreationRejectionKeepsOnlySafeReasonCodes()
    {
        using var handler = new StubHttpHandler((_, _) => Task.FromResult(StubHttpHandler.JsonResponse(
            HttpStatusCode.UnprocessableEntity,
            """{"detail":{"code":"creation_rejected","reasons":["spread_too_wide","bad reason!",7]}}""")));
        using var http = Http(handler);
        var key = new PaperSignalKey(Guid.NewGuid(), "bitvavo", "1m", "2026-01-05T10:00:00.123456Z", "s", "1");

        var result = await Client(http).CreateProposalAsync(ProposalId, key, CancellationToken.None);

        Assert.Equal("creation_rejected", result.Error!.Code);
        Assert.Equal(["spread_too_wide"], result.Error.Reasons);
    }

    [Fact]
    public async Task UncertainMutationsAreReportedAndNeverRetried()
    {
        using var failing = new StubHttpHandler((_, _) => throw new HttpRequestException("connection reset"));
        using var invalid = new StubHttpHandler((_, _) =>
            Task.FromResult(StubHttpHandler.JsonResponse(HttpStatusCode.OK, """{"proposal":null}""")));
        using var failingHttp = Http(failing);
        using var invalidHttp = Http(invalid);

        var lost = await Client(failingHttp).ApproveProposalAsync(ProposalId, CancellationToken.None);
        var unreadable = await Client(invalidHttp).ApproveProposalAsync(ProposalId, CancellationToken.None);
        var read = await Client(failingHttp).GetStateAsync(CancellationToken.None);

        Assert.Equal((LiveApiErrorKind.ConnectionFailed, true), (lost.Error!.Kind, lost.Error.IsUncertain));
        Assert.Equal((LiveApiErrorKind.InvalidResponse, true), (unreadable.Error!.Kind, unreadable.Error.IsUncertain));
        Assert.False(read.Error!.IsUncertain);
        Assert.Equal(2, failing.RequestUris.Count);
        Assert.Single(invalid.RequestUris);
    }

    [Theory]
    [InlineData("""{"status":"armed","block_reasons":[],"cap_quote":"100","submission_open":true,"extra":1}""")]
    [InlineData("""{"status":"live","block_reasons":[],"cap_quote":"100","submission_open":true}""")]
    [InlineData("""{"status":"armed","block_reasons":["protection"],"cap_quote":"100","submission_open":true}""")]
    [InlineData("""{"status":"armed","block_reasons":[],"cap_quote":"1e","submission_open":true}""")]
    public async Task InvalidStateIsRefused(string body)
    {
        using var handler = new StubHttpHandler((_, _) =>
            Task.FromResult(StubHttpHandler.JsonResponse(HttpStatusCode.OK, body)));
        using var http = Http(handler);

        var result = await Client(http).GetStateAsync(CancellationToken.None);

        Assert.Equal(LiveApiErrorKind.InvalidResponse, result.Error!.Kind);
    }

    [Fact]
    public async Task ProposalWithAnotherIdOrNonUtcTimestampIsRefused()
    {
        var otherId = LiveFixtures.Proposal(Guid.NewGuid());
        var localTime = LiveFixtures.Proposal(ProposalId).Replace(
            "2026-01-05T10:01:30Z", "2026-01-05T11:01:30+01:00", StringComparison.Ordinal);
        foreach (var body in new[] { otherId, localTime })
        {
            using var handler = new StubHttpHandler((_, _) =>
                Task.FromResult(StubHttpHandler.JsonResponse(HttpStatusCode.OK, body)));
            using var http = Http(handler);

            var result = await Client(http).GetProposalAsync(ProposalId, CancellationToken.None);

            Assert.Equal(LiveApiErrorKind.InvalidResponse, result.Error!.Kind);
        }
    }

    [Fact]
    public async Task RedirectsAreNotFollowed()
    {
        using var handler = new StubHttpHandler((_, _) =>
        {
            var response = new HttpResponseMessage(HttpStatusCode.TemporaryRedirect);
            response.Headers.Location = new Uri("https://elsewhere.invalid/api/v1/live/disable");
            response.Content = new StringContent("{}", Encoding.UTF8, "application/json");
            return Task.FromResult(response);
        });
        using var http = Http(handler);

        var result = await Client(http).DisableAsync(CancellationToken.None);

        Assert.Equal(LiveApiErrorKind.UnexpectedStatus, result.Error!.Kind);
        Assert.Single(handler.RequestUris);
    }

    private static HttpClient Http(HttpMessageHandler handler) =>
        new(handler, disposeHandler: false) { BaseAddress = new Uri("https://live.invalid/") };

    private static LiveTradingApiClient Client(HttpClient http) =>
        new(http, Options.Create(new LiveTradingOptions { Enabled = true, BackendOperatorToken = Token }),
            NullLogger<LiveTradingApiClient>.Instance);
}
