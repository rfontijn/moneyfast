using System.Collections.Concurrent;
using System.Net;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.AspNetCore.WebUtilities;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;

namespace ScalpAI.Web.Tests;

public sealed class LiveTradingWebTests
{
    private const string Username = "live-operator";
    private const string Password = "test-only-password";
    private const string LiveToken = "LIVEabcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    private const string PaperToken = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-";
    private const string AdminToken = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";
    private const string InstrumentId = "00000000-0000-4000-8000-000000000001";
    private const string CandleOpenTime = "2026-01-05T10:00:00.123456Z";
    private static readonly Guid ProposalId = Guid.Parse("00000000-0000-4000-8000-0000000000a1");

    [Fact]
    public async Task DisabledByDefaultHasNoRoutesNavigationOrClient()
    {
        var backend = new FakeLiveBackend();
        await using var factory = CreateFactory(backend, enabled: null);
        using var client = CreateClient(factory);

        using var page = await client.GetAsync("/live");
        using var home = await client.GetAsync("/");

        Assert.Equal(HttpStatusCode.NotFound, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        Assert.Null(factory.Services.GetService<LiveTradingApiClient>());
        Assert.False(factory.Services.GetRequiredService<IOptions<LiveTradingOptions>>().Value.Enabled);
        Assert.DoesNotContain(
            factory.Services.GetRequiredService<EndpointDataSource>().Endpoints.OfType<RouteEndpoint>(),
            endpoint => endpoint.RoutePattern.RawText?.TrimStart('/').StartsWith("live", StringComparison.Ordinal) == true);
        Assert.DoesNotContain("href=\"live\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.Requests);
    }

    [Theory]
    [InlineData(false, LiveToken, "https://backend.test/")]
    [InlineData(true, "", "https://backend.test/")]
    [InlineData(true, "not-a-valid-token!", "https://backend.test/")]
    [InlineData(true, PaperToken, "https://backend.test/")]
    [InlineData(true, AdminToken, "https://backend.test/")]
    [InlineData(true, LiveToken, "http://backend.example.com/")]
    public async Task InvalidOptionsFailAtStartupWithoutDisclosingTheToken(
        bool paperEnabled, string liveToken, string backendUrl)
    {
        var backend = new FakeLiveBackend();
        await using var factory = CreateFactory(
            backend, enabled: true, paperEnabled: paperEnabled, liveToken: liveToken, backendUrl: backendUrl);

        var error = Assert.ThrowsAny<Exception>(() => factory.CreateClient());
        var validation = Assert.IsType<OptionsValidationException>(error.GetBaseException());
        Assert.Contains("LiveTrading", validation.Message, StringComparison.Ordinal);
        if (liveToken.Length > 0)
        {
            Assert.DoesNotContain(liveToken, validation.Message, StringComparison.Ordinal);
        }

        Assert.Empty(backend.Requests);
    }

    [Fact]
    public async Task RejectsPlainHttpAnonymousAndMissingAntiforgeryBeforeTheBackend()
    {
        var backend = new FakeLiveBackend();
        await using var factory = CreateFactory(backend);
        using var http = CreateClient(factory, "http");
        using var https = CreateClient(factory);

        using var insecure = await http.GetAsync("/live");
        using var anonymous = await https.GetAsync("/live");
        using var anonymousStop = await https.PostAsync("/live?handler=Disable", content: null);
        await LoginAsync(https);
        using var forged = await https.PostAsync("/live?handler=Disable", content: null);

        Assert.Equal(HttpStatusCode.BadRequest, insecure.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, anonymousStop.StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, forged.StatusCode);
        Assert.All(new[] { insecure, anonymous, forged }, response => Assert.True(response.Headers.CacheControl?.NoStore));
        Assert.Empty(backend.Requests);
    }

    [Fact]
    public async Task OverviewShowsTheClosedGateOverdueProtectionIncidentsAndProposals()
    {
        var backend = new FakeLiveBackend { SubmissionOpen = false, Overdue = true };
        var incident = Guid.NewGuid();
        var order = Guid.NewGuid();
        backend.Incidents.Add(LiveFixtures.Incident(incident, orderId: order));
        backend.Incidents.Add(LiveFixtures.Incident(Guid.NewGuid(), kind: "protection", orderId: Guid.NewGuid()));
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        using var home = await client.GetAsync("/");
        Assert.Contains("href=\"live\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        await LoginAsync(client);

        using var page = await client.GetAsync("/live");
        var html = await page.Content.ReadAsStringAsync();

        Assert.Equal(HttpStatusCode.OK, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        Assert.Contains("data-live=\"submission-closed\"", html, StringComparison.Ordinal);
        Assert.Contains("data-live=\"protection-overdue\"", html, StringComparison.Ordinal);
        Assert.Contains("data-live=\"emergency-stop\"", html, StringComparison.Ordinal);
        Assert.Equal(2, Regex.Matches(html, "data-live=\"incident\"").Count);
        // Only the unknown submission can be released; every incident can be resolved.
        Assert.Single(Regex.Matches(html, "name=\"order_id\""));
        Assert.Contains($"value=\"{order}\"", html, StringComparison.Ordinal);
        Assert.Equal(2, Regex.Matches(html, "name=\"incident_id\"").Count);
        Assert.Contains($"/live/proposals/{ProposalId}", html, StringComparison.Ordinal);
        Assert.Contains("99.0000000000000000001", await (await client.GetAsync($"/live/proposals/{ProposalId}"))
            .Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.DoesNotContain(LiveToken, html, StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);
    }

    [Fact]
    public async Task EmergencyStopSendsOneDisableEvenWhenTheStateIsUnreadable()
    {
        var backend = new FakeLiveBackend { StateFails = true };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync("/live");
        var html = await page.Content.ReadAsStringAsync();
        Assert.Contains("Live state unavailable", html, StringComparison.Ordinal);

        using var stop = await client.PostAsync("/live?handler=Disable", Form(html));

        Assert.Equal(HttpStatusCode.OK, stop.StatusCode);
        Assert.Contains("Emergency stop applied", await stop.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Equal(["POST /api/v1/live/disable"], backend.Mutations);
    }

    [Fact]
    public async Task ArmRequiresAnExplicitConfirmation()
    {
        var backend = new FakeLiveBackend { Status = "disabled" };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync("/live")).Content.ReadAsStringAsync();

        using var unconfirmed = await client.PostAsync("/live?handler=Arm", Form(html));
        Assert.Contains("Nothing was changed", await unconfirmed.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);

        using var confirmed = await client.PostAsync("/live?handler=Arm", Form(html, ("confirm_arm", "true")));
        Assert.Contains("armed", await confirmed.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Equal(["POST /api/v1/live/arm"], backend.Mutations);
    }

    [Fact]
    public async Task IncidentActionsRequireAReasonAndReleaseAlsoTheBitvavoCheck()
    {
        var backend = new FakeLiveBackend();
        var incident = Guid.NewGuid();
        var order = Guid.NewGuid();
        backend.Incidents.Add(LiveFixtures.Incident(incident, orderId: order));
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync("/live")).Content.ReadAsStringAsync();

        await client.PostAsync("/live?handler=Resolve", Form(html, ("incident_id", incident.ToString()), ("reason", " ")));
        await client.PostAsync("/live?handler=Release",
            Form(html, ("order_id", order.ToString()), ("reason", "Checked Bitvavo")));
        Assert.Empty(backend.Mutations);

        await client.PostAsync("/live?handler=Resolve",
            Form(html, ("incident_id", incident.ToString()), ("reason", " Checked Bitvavo history ")));
        await client.PostAsync("/live?handler=Release",
            Form(html, ("order_id", order.ToString()), ("reason", "Not on Bitvavo"), ("confirm_checked", "true")));

        Assert.Equal(
            [$"POST /api/v1/live/incidents/{incident}/resolve", $"POST /api/v1/live/orders/{order}/release-unknown"],
            backend.Mutations);
        Assert.Equal(["{\"reason\":\"Checked Bitvavo history\"}", "{\"reason\":\"Not on Bitvavo\"}"], backend.ReasonBodies);
    }

    [Fact]
    public async Task PrepareChecksTheCurrentSignalAndCreatesWithOneStableId()
    {
        var backend = new FakeLiveBackend { ProposalExists = false };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var redirect = await client.GetAsync(PrepareUrl());
        Assert.Equal(HttpStatusCode.Redirect, redirect.StatusCode);
        var location = redirect.Headers.Location!.OriginalString;
        var proposalId = Guid.Parse(QueryHelpers.ParseQuery(new Uri("https://localhost" + location).Query)["proposal_id"]!);
        using var page = await client.GetAsync(location);
        var html = await page.Content.ReadAsStringAsync();
        Assert.Contains("Create live proposal", html, StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);

        using var created = await client.PostAsync("/live/prepare", PrepareForm(html, proposalId));

        Assert.Equal(HttpStatusCode.Redirect, created.StatusCode);
        Assert.Equal($"/live/proposals/{proposalId}", created.Headers.Location?.OriginalString);
        Assert.Equal(["POST /api/v1/live/proposals"], backend.Mutations);
        Assert.Equal(proposalId, backend.CreatedId);
    }

    [Fact]
    public async Task PrepareDoesNotCreateForAStaleSignal()
    {
        var backend = new FakeLiveBackend { ProposalExists = false, SignalCurrent = false };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync(PrepareUrl() + "&proposal_id=" + ProposalId)).Content.ReadAsStringAsync();
        Assert.Contains("no longer current", html, StringComparison.Ordinal);

        // The page offers no form; replay an earlier form with a valid antiforgery token.
        var tokenPage = await (await client.GetAsync("/live")).Content.ReadAsStringAsync();
        using var post = await client.PostAsync("/live/prepare", PrepareForm(tokenPage, ProposalId));

        Assert.Contains("No proposal was created", await post.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);
    }

    [Theory]
    [InlineData(false, "armed")]
    [InlineData(true, "disabled")]
    [InlineData(true, "blocked")]
    public async Task ApprovalIsNotOfferedOrSentWithoutAnOpenGateAndArmedState(bool submissionOpen, string status)
    {
        var backend = new FakeLiveBackend { SubmissionOpen = submissionOpen, Status = status };
        if (status == "blocked")
        {
            backend.BlockReasons = "\"unknown_submit\"";
        }

        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync($"/live/proposals/{ProposalId}/confirm")).Content.ReadAsStringAsync();
        Assert.DoesNotContain("data-live=\"approve\"", html, StringComparison.Ordinal);

        var tokenPage = await (await client.GetAsync("/live")).Content.ReadAsStringAsync();
        using var post = await client.PostAsync(
            $"/live/proposals/{ProposalId}/confirm?handler=Approve", Form(tokenPage));

        Assert.Contains("No approval was sent", await post.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);
    }

    [Fact]
    public async Task ViewingNeverApprovesAndAnExplicitApprovalSendsOnceAndShowsTheOutcome()
    {
        var backend = new FakeLiveBackend();
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        await client.GetAsync($"/live/proposals/{ProposalId}");
        var html = await (await client.GetAsync($"/live/proposals/{ProposalId}/confirm")).Content.ReadAsStringAsync();
        await client.GetAsync($"/live/proposals/{ProposalId}/confirm");
        Assert.Contains("data-live=\"approve\"", html, StringComparison.Ordinal);
        Assert.Empty(backend.Mutations);

        using var approve = await client.PostAsync($"/live/proposals/{ProposalId}/confirm?handler=Approve", Form(html));

        Assert.Equal(HttpStatusCode.Redirect, approve.StatusCode);
        var location = approve.Headers.Location!.OriginalString;
        Assert.Equal($"/live/proposals/{ProposalId}?outcome=submitted", location);
        var details = await (await client.GetAsync(location)).Content.ReadAsStringAsync();
        Assert.Contains("data-live=\"outcome\"", details, StringComparison.Ordinal);
        Assert.Contains("single protective stop", details, StringComparison.Ordinal);
        Assert.Equal([$"POST /api/v1/live/proposals/{ProposalId}/approve"], backend.Mutations);

        var forged = await (await client.GetAsync($"/live/proposals/{ProposalId}?outcome=<b>x</b>"))
            .Content.ReadAsStringAsync();
        Assert.DoesNotContain("data-live=\"outcome\"", forged, StringComparison.Ordinal);
    }

    [Fact]
    public async Task UncertainApprovalIsNeverRetriedAndOffersNoSecondApproval()
    {
        var backend = new FakeLiveBackend { ApproveFails = true };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync($"/live/proposals/{ProposalId}/confirm")).Content.ReadAsStringAsync();

        using var approve = await client.PostAsync($"/live/proposals/{ProposalId}/confirm?handler=Approve", Form(html));
        var result = await approve.Content.ReadAsStringAsync();

        Assert.Equal(HttpStatusCode.OK, approve.StatusCode);
        Assert.Contains("outcome is unknown", result, StringComparison.Ordinal);
        Assert.DoesNotContain("data-live=\"approve\"", result, StringComparison.Ordinal);
        Assert.Equal([$"POST /api/v1/live/proposals/{ProposalId}/approve"], backend.Mutations);
    }

    [Fact]
    public async Task CancelIsAnExplicitPostAndTerminalProposalsHaveNoActions()
    {
        var backend = new FakeLiveBackend();
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        var html = await (await client.GetAsync($"/live/proposals/{ProposalId}")).Content.ReadAsStringAsync();

        using var cancel = await client.PostAsync($"/live/proposals/{ProposalId}?handler=Cancel", Form(html));
        Assert.Equal(HttpStatusCode.Redirect, cancel.StatusCode);
        var after = await (await client.GetAsync($"/live/proposals/{ProposalId}")).Content.ReadAsStringAsync();

        Assert.Equal([$"POST /api/v1/live/proposals/{ProposalId}/cancel"], backend.Mutations);
        Assert.DoesNotContain("Cancel proposal", after, StringComparison.Ordinal);
        Assert.DoesNotContain("/confirm", after, StringComparison.Ordinal);
    }

    private static string PrepareUrl() => QueryHelpers.AddQueryString("/live/prepare", new Dictionary<string, string?>
    {
        ["instrument_id"] = InstrumentId,
        ["source"] = "bitvavo",
        ["timeframe"] = "1m",
        ["candle_open_time"] = CandleOpenTime,
        ["strategy_id"] = "ema_trend_rsi",
        ["strategy_version"] = "1.0.0",
    });

    private static FormUrlEncodedContent PrepareForm(string html, Guid proposalId) =>
        Form(html,
            ("proposal_id", proposalId.ToString("D")),
            ("instrument_id", InstrumentId),
            ("source", "bitvavo"),
            ("timeframe", "1m"),
            ("candle_open_time", CandleOpenTime),
            ("strategy_id", "ema_trend_rsi"),
            ("strategy_version", "1.0.0"));

    private static FormUrlEncodedContent Form(string html, params (string Name, string Value)[] fields)
    {
        var values = new Dictionary<string, string> { ["__RequestVerificationToken"] = AntiforgeryToken(html) };
        foreach (var (name, value) in fields)
        {
            values[name] = value;
        }

        return new FormUrlEncodedContent(values);
    }

    private static string AntiforgeryToken(string html)
    {
        var match = Regex.Match(html,
            """<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"[^>]*>""",
            RegexOptions.CultureInvariant);
        Assert.True(match.Success);
        return WebUtility.HtmlDecode(match.Groups[1].Value);
    }

    private static async Task LoginAsync(HttpClient client)
    {
        using var page = await client.GetAsync("/paper/login");
        using var login = await client.PostAsync("/paper/login", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = AntiforgeryToken(await page.Content.ReadAsStringAsync()),
                ["Username"] = Username,
                ["Password"] = Password,
            }));
        Assert.Equal(HttpStatusCode.Redirect, login.StatusCode);
    }

    private static HttpClient CreateClient(WebApplicationFactory<Program> factory, string scheme = "https") =>
        factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            BaseAddress = new Uri($"{scheme}://localhost"),
            AllowAutoRedirect = false,
            HandleCookies = true,
        });

    private static WebApplicationFactory<Program> CreateFactory(
        FakeLiveBackend backend, bool? enabled = true, bool paperEnabled = true, string liveToken = LiveToken,
        string backendUrl = "https://backend.test/")
    {
        var hash = new PasswordHasher<string>().HashPassword(Username, Password);
        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Development");
            builder.UseSetting("Backend:BaseUrl", backendUrl);
            builder.UseSetting("PaperTrading:Enabled", paperEnabled.ToString());
            builder.UseSetting("PaperTrading:OperatorUsername", Username);
            builder.UseSetting("PaperTrading:OperatorPasswordHash", hash);
            builder.UseSetting("PaperTrading:BackendOperatorToken", PaperToken);
            builder.UseSetting("RuntimeAdmin:Enabled", "false");
            builder.UseSetting("RuntimeAdmin:BackendToken", AdminToken);
            builder.UseSetting("BackendEvents:Enabled", "false");
            if (enabled is { } value)
            {
                builder.UseSetting("LiveTrading:Enabled", value.ToString());
                builder.UseSetting("LiveTrading:BackendOperatorToken", liveToken);
            }

            builder.ConfigureTestServices(services =>
            {
                services.AddHttpClient<BackendApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                if (enabled == true)
                {
                    services.AddHttpClient<LiveTradingApiClient>()
                        .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                }
            });
        });
    }

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }

    /// <summary>An in-memory live API and signal endpoint; records every request it receives.</summary>
    private sealed class FakeLiveBackend : HttpMessageHandler
    {
        public string Status { get; set; } = "armed";
        public string BlockReasons { get; set; } = "";
        public bool SubmissionOpen { get; set; } = true;
        public bool StateFails { get; set; }
        public bool Overdue { get; set; }
        public bool ProposalExists { get; set; } = true;
        public bool SignalCurrent { get; set; } = true;
        public bool ApproveFails { get; set; }
        public string ProposalStatus { get; set; } = "pending";
        public Guid? CreatedId { get; private set; }
        public List<string> Incidents { get; } = [];
        public ConcurrentQueue<string> Requests { get; } = new();
        public List<string> Mutations { get; } = [];
        public List<string> ReasonBodies { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var path = request.RequestUri!.AbsolutePath;
            var line = $"{request.Method} {path}";
            Requests.Enqueue(line);
            if (path.StartsWith("/api/v1/live/", StringComparison.Ordinal))
            {
                Assert.Equal(LiveToken, request.Headers.Authorization?.Parameter);
            }
            else
            {
                Assert.Null(request.Headers.Authorization);
            }

            if (request.Method == HttpMethod.Post)
            {
                lock (Mutations)
                {
                    Mutations.Add(line);
                }
            }

            switch (request.Method.Method, path)
            {
                case ("GET", "/api/v1/signals/latest"):
                    return Json(HttpStatusCode.OK, Signals());
                case ("GET", "/api/v1/live/state"):
                    return StateFails
                        ? Json(HttpStatusCode.ServiceUnavailable, "{}")
                        : Json(HttpStatusCode.OK, LiveFixtures.State(Status, SubmissionOpen, BlockReasons));
                case ("POST", "/api/v1/live/disable"):
                    Status = "disabled";
                    return Json(HttpStatusCode.OK, LiveFixtures.State(Status, SubmissionOpen));
                case ("POST", "/api/v1/live/arm"):
                    Status = "armed";
                    return Json(HttpStatusCode.OK, LiveFixtures.State(Status, SubmissionOpen));
                case ("GET", "/api/v1/live/proposals"):
                    return Json(HttpStatusCode.OK, ProposalExists ? $"[{LiveFixtures.Proposal(ProposalId, ProposalStatus)}]" : "[]");
                case ("POST", "/api/v1/live/proposals"):
                    {
                        var body = await request.Content!.ReadAsStringAsync(cancellationToken);
                        CreatedId = Guid.Parse(System.Text.Json.JsonDocument.Parse(body).RootElement
                            .GetProperty("proposal_id").GetString()!);
                        ProposalExists = true;
                        return Json(HttpStatusCode.Created, LiveFixtures.Proposal(CreatedId.Value));
                    }
                case ("GET", "/api/v1/live/positions"):
                    return Json(HttpStatusCode.OK, $"[{LiveFixtures.Position(Overdue, withStop: !Overdue)}]");
                case ("GET", "/api/v1/live/incidents"):
                    return Json(HttpStatusCode.OK, $"[{string.Join(',', Incidents)}]");
            }

            if (request.Method == HttpMethod.Post &&
                (path.EndsWith("/resolve", StringComparison.Ordinal) ||
                 path.EndsWith("/release-unknown", StringComparison.Ordinal)))
            {
                ReasonBodies.Add(await request.Content!.ReadAsStringAsync(cancellationToken));
                return new HttpResponseMessage(HttpStatusCode.NoContent);
            }

            var prefix = "/api/v1/live/proposals/";
            if (path.StartsWith(prefix, StringComparison.Ordinal))
            {
                var rest = path[prefix.Length..].Split('/');
                var id = Guid.Parse(rest[0]);
                if (rest.Length == 1)
                {
                    return ProposalExists || id == CreatedId
                        ? Json(HttpStatusCode.OK, LiveFixtures.Proposal(id, ProposalStatus))
                        : Json(HttpStatusCode.NotFound, """{"detail":{"code":"not_found"}}""");
                }

                Assert.Null(request.Content);
                if (rest[1] == "approve")
                {
                    if (ApproveFails)
                    {
                        throw new HttpRequestException("connection reset");
                    }

                    ProposalStatus = "approved";
                    return Json(HttpStatusCode.OK, LiveFixtures.Approval(id));
                }

                if (rest[1] == "cancel")
                {
                    ProposalStatus = "cancelled";
                    return Json(HttpStatusCode.OK, LiveFixtures.Proposal(id, ProposalStatus));
                }
            }

            return Json(HttpStatusCode.NotFound, "{}");
        }

        private string Signals() => $$"""
            {
              "scan_id":"00000000-0000-4000-8000-0000000000aa",
              "as_of":"2026-01-05T10:01:00Z","checked_at":"2026-01-05T10:01:12Z",
              "strategy_id":"ema_trend_rsi","strategy_version":"1.0.0",
              "items":[{
                "target":{"instrument_id":"{{InstrumentId}}","source":"bitvavo","timeframe":"1m"},
                "status":"{{(SignalCurrent ? "signal" : "no_signal")}}","reasons":[],
                "evaluation":{"status":"evaluated","direction":"long","entry_conditions":[],
                  "exit_conditions":[],"exit_long":false,"reasons":[],"explanation":"Long setup."},
                "signal":{{(SignalCurrent ? Signal() : "null")}}
              }]
            }
            """;

        private static string Signal() => $$"""
            {"instrument_id":"{{InstrumentId}}","source":"bitvavo","timeframe":"1m",
             "candle_open_time":"{{CandleOpenTime}}","candle_close_time":"2026-01-05T10:01:00.123456Z",
             "signal_time":"2026-01-05T10:01:00.123456Z","direction":"long",
             "strategy_id":"ema_trend_rsi","strategy_version":"1.0.0",
             "reference_entry_price":"100","stop_loss":"99","take_profit":"102","technical_score":"72.5",
             "supporting_indicators":[["ema_9","100"]],"explanation":"Current LONG signal."}
            """;

        private static HttpResponseMessage Json(HttpStatusCode status, string body) =>
            StubHttpHandler.JsonResponse(status, body);
    }
}
