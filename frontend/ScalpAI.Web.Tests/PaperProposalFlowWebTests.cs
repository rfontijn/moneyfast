using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.AspNetCore.WebUtilities;
using Microsoft.Extensions.DependencyInjection;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;

namespace ScalpAI.Web.Tests;

public sealed class PaperProposalFlowWebTests
{
    private const string Username = "paper-operator";
    private const string Password = "test-only-password";
    private const string OperatorToken = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";
    private const string InstrumentId = "00000000-0000-4000-8000-000000000001";
    private const string StrategyId = "ema_trend_rsi";
    private const string StrategyVersion = "1.0.0";
    private const string CandleOpenTime = "2026-01-05T10:00:00.123456Z";

    [Fact]
    public async Task CurrentLongRequiresCreateThenSeparateExplicitApprovalToFill()
    {
        using var backend = new PaperFlowHandler();
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        await LoginAsync(client);

        var originalPrepareUrl = QueryHelpers.AddQueryString("/paper/prepare", new Dictionary<string, string?>
        {
            ["instrument_id"] = InstrumentId,
            ["source"] = "bitvavo",
            ["timeframe"] = "1m",
            ["candle_open_time"] = CandleOpenTime,
            ["strategy_id"] = StrategyId,
            ["strategy_version"] = StrategyVersion,
        });
        using var prepareRedirect = await client.GetAsync(originalPrepareUrl);
        Assert.Equal(HttpStatusCode.Redirect, prepareRedirect.StatusCode);
        var canonicalPrepareUri = new Uri(client.BaseAddress!, prepareRedirect.Headers.Location!);
        var proposalId = Guid.Parse(QueryHelpers.ParseQuery(canonicalPrepareUri.Query)["proposal_id"].ToString());
        var canonicalPrepareUrl = canonicalPrepareUri.PathAndQuery;

        using var prepare = await client.GetAsync(canonicalPrepareUrl);
        var prepareHtml = await prepare.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, prepare.StatusCode);
        Assert.Contains("Create paper proposal", prepareHtml, StringComparison.Ordinal);
        Assert.DoesNotContain(OperatorToken, prepareHtml, StringComparison.Ordinal);
        Assert.Empty(backend.PaperMutations);

        // Refreshing or revisiting the prepare page is read-only.
        using var prepareRefresh = await client.GetAsync(canonicalPrepareUrl);
        Assert.Equal(HttpStatusCode.OK, prepareRefresh.StatusCode);
        Assert.Empty(backend.PaperMutations);

        var prepareToken = ExtractAntiforgeryToken(prepareHtml);
        using var create = await client.PostAsync(canonicalPrepareUrl, new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = prepareToken,
                ["proposal_id"] = proposalId.ToString("D"),
                ["instrument_id"] = InstrumentId,
                ["source"] = "bitvavo",
                ["timeframe"] = "1m",
                ["candle_open_time"] = CandleOpenTime,
                ["strategy_id"] = StrategyId,
                ["strategy_version"] = StrategyVersion,
            }));
        Assert.Equal(HttpStatusCode.Redirect, create.StatusCode);
        Assert.Equal($"/paper/proposals/{proposalId:D}", create.Headers.Location?.OriginalString);
        Assert.Equal(new[] { "create" }, backend.PaperMutations);
        Assert.Equal(proposalId, backend.CreatedProposalId);

        using var details = await client.GetAsync($"/paper/proposals/{proposalId:D}");
        var detailsHtml = await details.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, details.StatusCode);
        Assert.Contains("pending", detailsHtml, StringComparison.Ordinal);
        Assert.Contains("Review and confirm approval", detailsHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Approve paper trade", detailsHtml, StringComparison.Ordinal);
        Assert.Equal(new[] { "create" }, backend.PaperMutations);

        using var confirm = await client.GetAsync($"/paper/proposals/{proposalId:D}/confirm");
        var confirmHtml = await confirm.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, confirm.StatusCode);
        Assert.Contains("Approve paper trade", confirmHtml, StringComparison.Ordinal);
        Assert.Equal(new[] { "create" }, backend.PaperMutations);
        using var confirmRefresh = await client.GetAsync($"/paper/proposals/{proposalId:D}/confirm");
        Assert.Equal(HttpStatusCode.OK, confirmRefresh.StatusCode);
        Assert.Equal(new[] { "create" }, backend.PaperMutations);

        var confirmToken = ExtractAntiforgeryToken(confirmHtml);
        using var approve = await client.PostAsync(
            $"/paper/proposals/{proposalId:D}/confirm?handler=Approve",
            new FormUrlEncodedContent(
                new Dictionary<string, string> { ["__RequestVerificationToken"] = confirmToken }));
        Assert.Equal(HttpStatusCode.Redirect, approve.StatusCode);
        Assert.Equal(new[] { "create", "approve" }, backend.PaperMutations);

        using var filled = await client.GetAsync($"/paper/proposals/{proposalId:D}");
        var filledHtml = await filled.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, filled.StatusCode);
        Assert.Contains("filled", filledHtml, StringComparison.Ordinal);
        Assert.Contains("Simulated paper fill", filledHtml, StringComparison.Ordinal);
        Assert.Contains("2.80750000000000000003075", filledHtml, StringComparison.Ordinal);
        Assert.Contains("1125.80750000000000001233075", filledHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Approve paper trade", filledHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Cancel paper proposal", filledHtml, StringComparison.Ordinal);
        Assert.DoesNotContain(OperatorToken, filledHtml, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("no_signal")]
    [InlineData("unavailable")]
    public async Task StaleOrUnavailableCurrentSignalNeverCreatesProposal(string signalMode)
    {
        using var backend = new PaperFlowHandler(signalMode: signalMode);
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        await LoginAsync(client);

        var originalPrepareUrl = PrepareUrl();
        using var redirect = await client.GetAsync(originalPrepareUrl);
        var canonicalUri = new Uri(client.BaseAddress!, redirect.Headers.Location!);
        using var prepare = await client.GetAsync(canonicalUri.PathAndQuery);
        var html = await prepare.Content.ReadAsStringAsync();

        Assert.Equal(HttpStatusCode.OK, prepare.StatusCode);
        Assert.Contains(
            signalMode == "unavailable" ? "Could not verify the current signal" : "no longer current",
            html,
            StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("Create paper proposal", html, StringComparison.Ordinal);
        Assert.Empty(backend.PaperMutations);
    }

    [Fact]
    public async Task UncertainCreateReadsSameIdAndExplicitRetryReusesSameIntent()
    {
        using var backend = new PaperFlowHandler(createFailuresBeforeSave: 1);
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        await LoginAsync(client);

        using var redirect = await client.GetAsync(PrepareUrl());
        var canonicalUri = new Uri(client.BaseAddress!, redirect.Headers.Location!);
        var canonicalUrl = canonicalUri.PathAndQuery;
        using var prepare = await client.GetAsync(canonicalUrl);
        var firstHtml = await prepare.Content.ReadAsStringAsync();
        var proposalId = Guid.Parse(QueryHelpers.ParseQuery(canonicalUri.Query)["proposal_id"].ToString());

        using var uncertain = await client.PostAsync(canonicalUrl, PrepareForm(firstHtml, proposalId));
        var uncertainHtml = await uncertain.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, uncertain.StatusCode);
        Assert.Contains("result is uncertain", uncertainHtml, StringComparison.Ordinal);
        Assert.Contains(proposalId.ToString("D"), uncertainHtml, StringComparison.Ordinal);
        // Prepare GET and POST each check the intent; the uncertain create is reconciled by one more GET.
        Assert.Equal(3, backend.ProposalReads.Count);
        Assert.All(backend.ProposalReads, readId => Assert.Equal(proposalId, readId));
        Assert.Equal(new[] { "create" }, backend.PaperMutations);

        // This is a separate user POST. It checks the signal again and sends the same UUID/key.
        using var retry = await client.PostAsync(canonicalUrl, PrepareForm(uncertainHtml, proposalId));
        Assert.Equal(HttpStatusCode.Redirect, retry.StatusCode);
        Assert.Equal(new[] { proposalId, proposalId }, backend.CreateIntentIds);
        Assert.Equal(2, backend.CreateBodies.Count);
        Assert.Equal(backend.CreateBodies[0], backend.CreateBodies[1]);
        Assert.Equal(new[] { "create", "create" }, backend.PaperMutations);
        Assert.Equal(1, backend.SignalReadsAfterCreateAttempts);
    }

    [Fact]
    public async Task CancelledProposalIsTerminalAndHasNoActionButtons()
    {
        using var backend = new PaperFlowHandler();
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        var proposalId = await CreatePendingProposalAsync(client);

        using var details = await client.GetAsync($"/paper/proposals/{proposalId:D}");
        var html = await details.Content.ReadAsStringAsync();
        using var cancel = await client.PostAsync(
            $"/paper/proposals/{proposalId:D}?handler=Cancel",
            new FormUrlEncodedContent(
                new Dictionary<string, string> { ["__RequestVerificationToken"] = ExtractAntiforgeryToken(html) }));
        Assert.Equal(HttpStatusCode.Redirect, cancel.StatusCode);
        Assert.Equal(new[] { "create", "cancel" }, backend.PaperMutations);

        using var terminal = await client.GetAsync($"/paper/proposals/{proposalId:D}");
        var terminalHtml = await terminal.Content.ReadAsStringAsync();
        Assert.Contains("cancelled", terminalHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Review and confirm approval", terminalHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Cancel paper proposal", terminalHtml, StringComparison.Ordinal);
    }

    [Fact]
    public async Task RejectedApprovalShowsBackendReasonAndNoTerminalActions()
    {
        using var backend = new PaperFlowHandler(rejectApproval: true);
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        var proposalId = await CreatePendingProposalAsync(client);

        using var confirm = await client.GetAsync($"/paper/proposals/{proposalId:D}/confirm");
        var confirmHtml = await confirm.Content.ReadAsStringAsync();
        using var approve = await client.PostAsync(
            $"/paper/proposals/{proposalId:D}/confirm?handler=Approve",
            new FormUrlEncodedContent(
                new Dictionary<string, string> { ["__RequestVerificationToken"] = ExtractAntiforgeryToken(confirmHtml) }));
        Assert.Equal(HttpStatusCode.Redirect, approve.StatusCode);

        using var terminal = await client.GetAsync($"/paper/proposals/{proposalId:D}");
        var terminalHtml = await terminal.Content.ReadAsStringAsync();
        Assert.Contains("rejected", terminalHtml, StringComparison.Ordinal);
        Assert.Contains("financial_terms_changed", terminalHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Approve paper trade", terminalHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("Cancel paper proposal", terminalHtml, StringComparison.Ordinal);
    }

    [Fact]
    public async Task Approval503StaysPendingUntilAnExplicitSameProposalRetry()
    {
        using var backend = new PaperFlowHandler(approveFailuresUnavailable: 1);
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);
        var proposalId = await CreatePendingProposalAsync(client);
        var confirmUrl = $"/paper/proposals/{proposalId:D}/confirm";

        using var confirmation = await client.GetAsync(confirmUrl);
        var confirmationHtml = await confirmation.Content.ReadAsStringAsync();
        using var unavailable = await client.PostAsync(
            confirmUrl + "?handler=Approve",
            new FormUrlEncodedContent(new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = ExtractAntiforgeryToken(confirmationHtml),
            }));
        var unavailableHtml = await unavailable.Content.ReadAsStringAsync();
        Assert.Equal(HttpStatusCode.OK, unavailable.StatusCode);
        Assert.Contains("503", unavailableHtml, StringComparison.Ordinal);
        Assert.Contains("pending", unavailableHtml, StringComparison.Ordinal);
        Assert.Contains("Approve paper trade", unavailableHtml, StringComparison.Ordinal);
        Assert.Equal(new[] { "create", "approve" }, backend.PaperMutations);

        using var explicitRetry = await client.PostAsync(
            confirmUrl + "?handler=Approve",
            new FormUrlEncodedContent(new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = ExtractAntiforgeryToken(unavailableHtml),
            }));
        Assert.Equal(HttpStatusCode.Redirect, explicitRetry.StatusCode);
        Assert.Equal(new[] { "create", "approve", "approve" }, backend.PaperMutations);
        Assert.Equal(proposalId, backend.CreatedProposalId);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task PaperPauseShowsFixedMessageWithoutRetryAction(bool approve)
    {
        using var backend = new PaperFlowHandler(pausedMutation: approve ? "approve" : "create");
        await using var factory = CreateFactory(backend);
        using var client = CreateHttpsClient(factory);

        HttpResponseMessage response;
        if (approve)
        {
            var id = await CreatePendingProposalAsync(client);
            var confirmUrl = $"/paper/proposals/{id:D}/confirm";
            using var page = await client.GetAsync(confirmUrl);
            response = await client.PostAsync(confirmUrl + "?handler=Approve", new FormUrlEncodedContent(
                new Dictionary<string, string>
                {
                    ["__RequestVerificationToken"] =
                        ExtractAntiforgeryToken(await page.Content.ReadAsStringAsync()),
                }));
        }
        else
        {
            await LoginAsync(client);
            using var redirect = await client.GetAsync(PrepareUrl());
            var uri = new Uri(client.BaseAddress!, redirect.Headers.Location!);
            var id = Guid.Parse(QueryHelpers.ParseQuery(uri.Query)["proposal_id"].ToString());
            using var page = await client.GetAsync(uri);
            response = await client.PostAsync(uri, PrepareForm(await page.Content.ReadAsStringAsync(), id));
        }

        using (response)
        {
            Assert.Equal(HttpStatusCode.OK, response.StatusCode);
            var html = await response.Content.ReadAsStringAsync();
            Assert.Contains("Paper trading is paused by the operator; nothing was created or approved",
                html, StringComparison.Ordinal);
            Assert.DoesNotContain(approve ? "Approve paper trade" : "Create paper proposal",
                html, StringComparison.Ordinal);
        }

        Assert.Equal(approve ? new[] { "create", "approve" } : new[] { "create" }, backend.PaperMutations);
    }

    private static string PrepareUrl() => QueryHelpers.AddQueryString("/paper/prepare", new Dictionary<string, string?>
    {
        ["instrument_id"] = InstrumentId,
        ["source"] = "bitvavo",
        ["timeframe"] = "1m",
        ["candle_open_time"] = CandleOpenTime,
        ["strategy_id"] = StrategyId,
        ["strategy_version"] = StrategyVersion,
    });

    private static FormUrlEncodedContent PrepareForm(string html, Guid proposalId) =>
        new(new Dictionary<string, string>
        {
            ["__RequestVerificationToken"] = ExtractAntiforgeryToken(html),
            ["proposal_id"] = proposalId.ToString("D"),
            ["instrument_id"] = InstrumentId,
            ["source"] = "bitvavo",
            ["timeframe"] = "1m",
            ["candle_open_time"] = CandleOpenTime,
            ["strategy_id"] = StrategyId,
            ["strategy_version"] = StrategyVersion,
        });

    private static async Task<Guid> CreatePendingProposalAsync(HttpClient client)
    {
        await LoginAsync(client);
        using var redirect = await client.GetAsync(PrepareUrl());
        var canonicalUri = new Uri(client.BaseAddress!, redirect.Headers.Location!);
        var proposalId = Guid.Parse(QueryHelpers.ParseQuery(canonicalUri.Query)["proposal_id"].ToString());
        using var prepare = await client.GetAsync(canonicalUri.PathAndQuery);
        var html = await prepare.Content.ReadAsStringAsync();
        using var create = await client.PostAsync(canonicalUri.PathAndQuery, PrepareForm(html, proposalId));
        Assert.Equal(HttpStatusCode.Redirect, create.StatusCode);
        return proposalId;
    }

    private static async Task LoginAsync(HttpClient client)
    {
        using var page = await client.GetAsync("/paper/login");
        var html = await page.Content.ReadAsStringAsync();
        var token = ExtractAntiforgeryToken(html);
        using var response = await client.PostAsync("/paper/login", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = token,
                ["Username"] = Username,
                ["Password"] = Password,
            }));
        Assert.Equal(HttpStatusCode.Redirect, response.StatusCode);
        Assert.Equal("/signals", response.Headers.Location?.OriginalString);
    }

    private static string ExtractAntiforgeryToken(string html)
    {
        var match = Regex.Match(
            html,
            """<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"[^>]*>""",
            RegexOptions.CultureInvariant);
        Assert.True(match.Success, "The form should render an antiforgery token.");
        return WebUtility.HtmlDecode(match.Groups[1].Value);
    }

    private static HttpClient CreateHttpsClient(WebApplicationFactory<Program> factory) =>
        factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            BaseAddress = new Uri("https://localhost"),
            AllowAutoRedirect = false,
            HandleCookies = true,
        });

    private static WebApplicationFactory<Program> CreateFactory(PaperFlowHandler handler)
    {
        var passwordHash = new PasswordHasher<string>().HashPassword(Username, Password);
        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Development");
            builder.UseSetting("Backend:BaseUrl", "https://backend.test/");
            builder.UseSetting("PaperTrading:Enabled", "true");
            builder.UseSetting("PaperTrading:OperatorUsername", Username);
            builder.UseSetting("PaperTrading:OperatorPasswordHash", passwordHash);
            builder.UseSetting("PaperTrading:BackendOperatorToken", OperatorToken);
            builder.ConfigureTestServices(services =>
            {
                services.AddHttpClient<BackendApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(handler));
                services.AddHttpClient<PaperTradingApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(handler));
            });
        });
    }

    private sealed class PaperFlowHandler(
        string signalMode = "signal",
        int createFailuresBeforeSave = 0,
        bool rejectApproval = false,
        int approveFailuresUnavailable = 0,
        string? pausedMutation = null) : HttpMessageHandler
    {
        public List<string> PaperMutations { get; } = [];
        public List<Guid> CreateIntentIds { get; } = [];
        public List<string> CreateBodies { get; } = [];
        public List<Guid> ProposalReads { get; } = [];
        public Guid? CreatedProposalId { get; private set; }
        public int SignalReadsAfterCreateAttempts { get; private set; }
        private string _status = "pending";
        private int _createFailuresBeforeSave = createFailuresBeforeSave;
        private int _approveFailuresUnavailable = approveFailuresUnavailable;

        protected override async Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (path == "/api/v1/signals/latest")
            {
                if (PaperMutations.Count > 0)
                {
                    SignalReadsAfterCreateAttempts++;
                }

                return signalMode == "unavailable"
                    ? Json(HttpStatusCode.ServiceUnavailable, """{"detail":{"code":"no_scan_available"}}""")
                    : Json(HttpStatusCode.OK, SignalsJson(signalMode == "no_signal"));
            }

            if (path == "/api/v1/paper/proposals" && request.Method == HttpMethod.Post)
            {
                var body = await request.Content!.ReadAsStringAsync(cancellationToken);
                using var document = JsonDocument.Parse(body);
                var proposalId = document.RootElement.GetProperty("proposal_id").GetGuid();
                CreateIntentIds.Add(proposalId);
                CreateBodies.Add(body);
                PaperMutations.Add("create");
                if (pausedMutation == "create")
                {
                    return Json(HttpStatusCode.Conflict, """{"detail":{"code":"paper_trading_paused"}}""");
                }

                if (_createFailuresBeforeSave > 0)
                {
                    _createFailuresBeforeSave--;
                    throw new HttpRequestException("test transport failure");
                }

                CreatedProposalId = proposalId;
                return Json(HttpStatusCode.Created, ProposalJson(proposalId, "pending"));
            }

            if (path.StartsWith("/api/v1/paper/proposals/", StringComparison.Ordinal))
            {
                var tail = path["/api/v1/paper/proposals/".Length..];
                var parts = tail.Split('/', StringSplitOptions.RemoveEmptyEntries);
                if (parts.Length >= 1 && Guid.TryParse(parts[0], out var id))
                {
                    if (parts.Length == 1 && request.Method == HttpMethod.Get)
                    {
                        ProposalReads.Add(id);
                        return id == CreatedProposalId
                            ? Json(HttpStatusCode.OK, ProposalJson(id, _status))
                            : Json(HttpStatusCode.NotFound, """{"detail":{"code":"not_found"}}""");
                    }

                    if (id == CreatedProposalId &&
                        parts.Length == 2 && parts[1] == "approve" && request.Method == HttpMethod.Post)
                    {
                        if (request.Content is not null)
                        {
                            return Json(HttpStatusCode.UnprocessableEntity, """{"detail":{"code":"body_not_allowed"}}""");
                        }

                        PaperMutations.Add("approve");
                        if (pausedMutation == "approve")
                        {
                            return Json(HttpStatusCode.Conflict, """{"detail":{"code":"paper_trading_paused"}}""");
                        }

                        if (_approveFailuresUnavailable > 0)
                        {
                            _approveFailuresUnavailable--;
                            return Json(HttpStatusCode.ServiceUnavailable,
                                """{"detail":{"code":"market_inputs_unavailable"}}""");
                        }

                        _status = rejectApproval ? "rejected" : "filled";
                        return Json(HttpStatusCode.OK, ProposalJson(id, _status));
                    }

                    if (id == CreatedProposalId &&
                        parts.Length == 2 && parts[1] == "cancel" && request.Method == HttpMethod.Post)
                    {
                        if (request.Content is not null)
                        {
                            return Json(HttpStatusCode.UnprocessableEntity, """{"detail":{"code":"body_not_allowed"}}""");
                        }

                        PaperMutations.Add("cancel");
                        _status = "cancelled";
                        return Json(HttpStatusCode.OK, ProposalJson(id, _status));
                    }
                }
            }

            return Json(HttpStatusCode.NotFound, """{"detail":{"code":"not_found"}}""");
        }

        private static HttpResponseMessage Json(HttpStatusCode status, string body) =>
            new(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };

        private static string SignalsJson(bool noSignal) => $$"""
            {
              "scan_id":"00000000-0000-4000-8000-0000000000aa",
              "as_of":"2026-01-05T10:01:00Z","checked_at":"2026-01-05T10:01:12Z",
              "strategy_id":"{{StrategyId}}","strategy_version":"{{StrategyVersion}}",
              "items":[{
                "target":{"instrument_id":"{{InstrumentId}}","source":"bitvavo","timeframe":"1m"},
                "status":"{{(noSignal ? "no_signal" : "signal")}}","reasons":[],
                "evaluation":{"status":"evaluated","direction":"long","entry_conditions":[],
                  "exit_conditions":[],"exit_long":false,"reasons":[],"explanation":"Long setup."},
                "signal":{{(noSignal ? "null" : SignalJson())}}
              }]
            }
            """;

        private static string SignalJson() => $$"""
            {"instrument_id":"{{InstrumentId}}","source":"bitvavo","timeframe":"1m",
                  "candle_open_time":"{{CandleOpenTime}}","candle_close_time":"2026-01-05T10:01:00.123456Z",
                  "signal_time":"2026-01-05T10:01:00.123456Z","direction":"long",
                  "strategy_id":"{{StrategyId}}","strategy_version":"{{StrategyVersion}}",
                  "reference_entry_price":"100.0000000000000000001","stop_loss":"99.0000000000000000001",
                  "take_profit":"102.0000000000000000001","technical_score":"72.5",
                  "supporting_indicators":[["ema_9","100.0000000000000000001"]],
                  "explanation":"Current LONG signal."}
            """;

        private static string ProposalJson(Guid id, string status)
        {
            var filledAt = "2026-01-05T10:02:00Z";
            var filled = status == "filled"
                ? "," + $$"""
                    "fill":{"mode":"paper","side":"buy","proposal_id":"{{id:D}}",
                      "instrument_id":"{{InstrumentId}}","source":"bitvavo","quote_asset":"EUR",
                      "filled_at":"{{filledAt}}","quantity":"2.00","price":"561.50000000000000000615",
                      "fee_rate":"0.0025","notional":"1123.0000000000000000123",
                      "fee":"2.80750000000000000003075","total_cost":"1125.80750000000000001233075"}
                    """
                : string.Empty;
            var updatedAt = status == "filled" ? filledAt : "2026-01-05T10:01:30Z";
            var reasons = status == "rejected" ? """["financial_terms_changed"]""" : "[]";
            return $$"""
                {
                  "proposal_id":"{{id:D}}","status":"{{status}}",
                  "instrument_id":"{{InstrumentId}}","source":"bitvavo","quote_asset":"EUR",
                  "reference_entry_price":"100.0000000000000000001",
                  "estimated_entry_fill":"100.1","estimated_stop_fill":"99.1",
                  "estimated_target_fill":"102.1","quantity":"2.00",
                  "stop_loss":"99.0","take_profit":"102.0",
                  "created_at":"2026-01-05T10:01:30Z","updated_at":"{{updatedAt}}",
                  "quote_observed_at":"2026-01-05T10:01:29.123456Z","reasons":{{reasons}}{{filled}}
                }
                """;
        }
    }

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }
}
