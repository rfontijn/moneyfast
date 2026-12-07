using System.Collections.Concurrent;
using System.Net;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using ScalpAI.Web.ApiClients;

namespace ScalpAI.Web.Tests;

public sealed class BacktestAdminWebTests
{
    private const string PageUrl = "/admin/backtests";
    private const string Username = "admin-operator";
    private const string Password = "test-only-password";
    private const string Token = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";
    private const string PaperToken = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-";
    private const string BackfillsPath = "/api/v1/admin/candle-backfills";
    private const string BacktestsPath = "/api/v1/admin/backtests";
    private static readonly Guid JobId = Guid.Parse("7d1c2b3a-4e5f-4a6b-8c7d-9e0f1a2b3c4d");

    [Fact]
    public async Task DisabledRuntimeAdminHidesPageNavigationAndClient()
    {
        var backend = new JobBackend();
        await using var factory = CreateFactory(backend, enabled: false);
        using var client = CreateClient(factory);

        using var page = await client.GetAsync(PageUrl);
        using var home = await client.GetAsync("/");

        Assert.Equal(HttpStatusCode.NotFound, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        Assert.Null(factory.Services.GetService<BacktestAdminApiClient>());
        Assert.DoesNotContain("href=\"admin/backtests\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.Requests);
    }

    [Fact]
    public async Task RejectsHttpMissingLoginAndMissingAntiforgeryBeforeBackend()
    {
        var backend = new JobBackend();
        await using var factory = CreateFactory(backend);
        using var http = CreateClient(factory, "http");
        using var https = CreateClient(factory);
        using var home = await https.GetAsync("/");
        Assert.Contains("href=\"admin/backtests\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);

        using var insecure = await http.GetAsync(PageUrl);
        using var anonymous = await https.GetAsync(PageUrl);
        Assert.Equal(HttpStatusCode.BadRequest, insecure.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
        Assert.True(insecure.Headers.CacheControl?.NoStore);
        Assert.True(anonymous.Headers.CacheControl?.NoStore);

        await LoginAsync(https);
        foreach (var handler in new[] { "StartBackfill", "CancelBackfill", "StartBacktest", "RecheckBackfill", "RecheckBacktest" })
        {
            using var missingToken = await https.PostAsync($"{PageUrl}?handler={handler}", content: null);
            Assert.Equal(HttpStatusCode.BadRequest, missingToken.StatusCode);
            Assert.True(missingToken.Headers.CacheControl?.NoStore);
        }

        Assert.Empty(backend.Requests);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task UnavailableSectionDoesNotBlockTheOther(bool backfillMissing)
    {
        var backend = new JobBackend
        {
            BackfillList = backfillMissing ? NotFound() : Ok("[]"),
            BacktestList = backfillMissing ? Ok("[]") : NotFound(),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var page = await client.GetAsync(PageUrl);

        Assert.Equal(HttpStatusCode.OK, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        var html = await page.Content.ReadAsStringAsync();
        Assert.Equal(backfillMissing, html.Contains("backfill endpoint is not available", StringComparison.Ordinal));
        Assert.Equal(!backfillMissing, html.Contains("The backtest endpoint is not available", StringComparison.Ordinal));
        Assert.Equal(!backfillMissing, html.Contains("handler=StartBackfill", StringComparison.Ordinal));
        Assert.Equal(backfillMissing, html.Contains("handler=StartBacktest", StringComparison.Ordinal));
        Assert.Contains(backfillMissing ? "No backtest jobs yet." : "No backfill jobs yet.", html, StringComparison.Ordinal);
        Assert.DoesNotContain(Token, html, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(HttpStatusCode.Accepted, "backtest_accepted", "accepted a new backtest job")]
    [InlineData(HttpStatusCode.OK, "backtest_existing", "no new job was started")]
    public async Task StartBacktestUsesClaimPostsOnceAndRedirectsToStatus(
        HttpStatusCode status, string outcome, string message)
    {
        var backend = new JobBackend
        {
            OnPost = async (request, cancellationToken) =>
            {
                Assert.Equal(BacktestsPath, request.RequestUri!.AbsolutePath);
                using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
                Assert.Equal(Username, body.RootElement.GetProperty("actor").GetString());
                Assert.Equal(JobId.ToString("D"), body.RootElement.GetProperty("job_id").GetString());
                Assert.Equal("1000.123456789012345678901234567890", body.RootElement.GetProperty("starting_cash").GetString());
                Assert.Equal("2026-01-01T00:00:00Z", body.RootElement.GetProperty("start").GetString());
                Assert.Equal("2026-01-01T12:30:00Z", body.RootElement.GetProperty("end").GetString());
                return Json(status, BacktestAdminJson.BacktestJob(JobId, "queued"));
            },
            BacktestDetail = Ok(BacktestAdminJson.BacktestDetail(JobId, status: "queued", report: "null")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);

        using var post = await client.PostAsync($"{PageUrl}?handler=StartBacktest",
            BacktestForm(await page.Content.ReadAsStringAsync()));

        Assert.Equal(HttpStatusCode.Redirect, post.StatusCode);
        var location = post.Headers.Location!.OriginalString;
        Assert.Contains($"backtest={JobId:D}", location, StringComparison.Ordinal);
        Assert.Contains($"outcome={outcome}", location, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);

        using var status2 = await client.GetAsync(location);
        var html = await status2.Content.ReadAsStringAsync();
        Assert.Contains(message, html, StringComparison.Ordinal);
        Assert.Contains("There is no progress indicator", html, StringComparison.Ordinal);
        Assert.DoesNotContain("aria-label=\"Backtest report\"", html, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Theory]
    [InlineData("connection", "Could not complete the connection to the backend admin API.")]
    [InlineData("gateway", "The backend admin API returned an unexpected response.")]
    [InlineData("invalid", "The backend returned an invalid response.")]
    public async Task UncertainStartKeepsSameJobIdAndOffersStatusCheck(string failure, string cause)
    {
        var backend = new JobBackend
        {
            // A gateway 502 or an unreadable 200 may follow a stored job, just like a lost connection.
            OnPost = failure switch
            {
                "gateway" => (_, _) => Task.FromResult(Json(HttpStatusCode.BadGateway, """{"detail":"raw-gateway-text"}""")),
                "invalid" => (_, _) => Task.FromResult(Json(HttpStatusCode.OK, """{"raw-gateway-text":true}""")),
                _ => (_, _) => throw new HttpRequestException("test connection failure"),
            },
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);

        using var post = await client.PostAsync($"{PageUrl}?handler=StartBacktest",
            BacktestForm(await page.Content.ReadAsStringAsync()));

        Assert.Equal(HttpStatusCode.OK, post.StatusCode);
        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains(cause + " The outcome is unknown", html, StringComparison.Ordinal);
        foreach (var other in new[] { "Could not complete the connection", "returned an unexpected response", "returned an invalid response" })
        {
            Assert.Equal(cause.Contains(other, StringComparison.Ordinal), html.Contains(other, StringComparison.Ordinal));
        }
        var statusLink = Regex.Match(html,
            """<a [^>]*>check the status of this job \(opens in a new tab\)</a>""", RegexOptions.CultureInvariant);
        Assert.True(statusLink.Success);
        Assert.Contains($"?backtest={JobId:D}\"", statusLink.Value, StringComparison.Ordinal);
        Assert.Contains("target=\"_blank\"", statusLink.Value, StringComparison.Ordinal);
        Assert.Contains("rel=\"noopener noreferrer\"", statusLink.Value, StringComparison.Ordinal);
        Assert.Contains("Keep this page open", html, StringComparison.Ordinal);
        Assert.Contains($"name=\"backtest.JobId\" value=\"{JobId:D}\"", html, StringComparison.Ordinal);
        Assert.Contains("value=\"1000.123456789012345678901234567890\"", html, StringComparison.Ordinal);
        Assert.Contains("value=\"0.0025\"", html, StringComparison.Ordinal);
        Assert.DoesNotContain("raw-gateway-text", html, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Fact]
    public async Task RefreshKeepsSelectedJobsButDropsOutcome()
    {
        var backtestId = Guid.Parse("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d");
        var backend = new JobBackend
        {
            BackfillDetail = Ok(BacktestAdminJson.Backfill(JobId, "running")),
            BacktestDetail = Ok(BacktestAdminJson.BacktestDetail(backtestId, status: "running", report: "null")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var selected = await client.GetAsync(
            $"{PageUrl}?backfill={JobId:D}&backtest={backtestId:D}&outcome=backfill_cancel_pending");
        using var overview = await client.GetAsync(PageUrl);

        var refresh = RefreshHref(await selected.Content.ReadAsStringAsync());
        Assert.Contains($"backfill={JobId:D}", refresh, StringComparison.Ordinal);
        Assert.Contains($"backtest={backtestId:D}", refresh, StringComparison.Ordinal);
        Assert.DoesNotContain("outcome", refresh, StringComparison.Ordinal);
        Assert.DoesNotContain("?", RefreshHref(await overview.Content.ReadAsStringAsync()), StringComparison.Ordinal);
    }

    [Fact]
    public async Task UnknownJobErrorCodeIsNeverShownLiterally()
    {
        var backend = new JobBackend
        {
            BacktestList = Ok("[" + BacktestAdminJson.BacktestJob(JobId, "failed", errorCode: "\"backend_new_code\"") + "]"),
            BacktestDetail = Ok(BacktestAdminJson.BacktestDetail(
                JobId, status: "failed", errorCode: "\"backend_new_code\"", report: "null")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var page = await client.GetAsync($"{PageUrl}?backtest={JobId:D}");

        var html = await page.Content.ReadAsStringAsync();
        Assert.DoesNotContain("backend_new_code", html, StringComparison.Ordinal);
        Assert.Contains("The backend returned an invalid response.", html, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("job_id_conflict", "already exists with different input")]
    [InlineData("backtest_in_progress", "A backtest job is already running.")]
    [InlineData("warmup_out_of_range", "250-candle warm-up")]
    public async Task StartRejectionsShowFixedMessages(string code, string message)
    {
        var status = code == "warmup_out_of_range" ? HttpStatusCode.UnprocessableEntity : HttpStatusCode.Conflict;
        var backend = new JobBackend
        {
            OnPost = (_, _) => Task.FromResult(
                Json(status, $$$"""{"detail":{"code":"{{{code}}}","message":"raw-backend-text"}}""")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);

        using var post = await client.PostAsync($"{PageUrl}?handler=StartBacktest",
            BacktestForm(await page.Content.ReadAsStringAsync()));

        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains(message, html, StringComparison.Ordinal);
        Assert.DoesNotContain("raw-backend-text", html, StringComparison.Ordinal);
        Assert.DoesNotContain("The outcome is unknown", html, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Theory]
    [InlineData("TakerFeeRate", "0,0025")]
    [InlineData("StartingCash", "1.000,50")]
    [InlineData("Start", "01-01-2026 00:00")]
    public async Task LocallyInvalidBacktestInputDoesNotCallBackend(string field, string value)
    {
        var backend = new JobBackend();
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);

        using var post = await client.PostAsync($"{PageUrl}?handler=StartBacktest",
            BacktestForm(await page.Content.ReadAsStringAsync(), ("backtest." + field, value)));

        Assert.Equal(HttpStatusCode.OK, post.StatusCode);
        Assert.Contains(field == "Start" ? "UTC date and time" : "dot as decimal separator",
            await post.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Equal(0, backend.PostCount);
    }

    [Fact]
    public async Task StartBackfillUsesClaimAndPostsOnce()
    {
        var backend = new JobBackend
        {
            OnPost = async (request, cancellationToken) =>
            {
                Assert.Equal(BackfillsPath, request.RequestUri!.AbsolutePath);
                using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
                Assert.Equal(Username, body.RootElement.GetProperty("actor").GetString());
                Assert.Equal("15m", body.RootElement.GetProperty("timeframe").GetString());
                Assert.Equal("BTC-EUR", body.RootElement.GetProperty("market").GetString());
                return Json(HttpStatusCode.Accepted, BacktestAdminJson.Backfill(JobId, "queued", timeframe: "15m"));
            },
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);

        using var post = await client.PostAsync($"{PageUrl}?handler=StartBackfill", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = AntiforgeryToken(await page.Content.ReadAsStringAsync()),
                ["backfill.JobId"] = JobId.ToString("D"),
                ["backfill.Market"] = "BTC-EUR",
                ["backfill.Timeframe"] = "15m",
                ["backfill.Start"] = "2026-01-01T00:00",
                ["backfill.End"] = "2026-01-02T00:00",
                ["actor"] = "untrusted-form-value",
                ["backfill.Actor"] = "untrusted-form-value",
            }));

        Assert.Equal(HttpStatusCode.Redirect, post.StatusCode);
        Assert.Contains("outcome=backfill_accepted", post.Headers.Location!.OriginalString, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Theory]
    [InlineData("running", "still reported the job as queued or running")]
    [InlineData("cancelled", "reported the job as cancelled")]
    [InlineData("succeeded", "had already finished")]
    public async Task CancelReportsBackendStatusWithoutPrematureSuccessClaim(string status, string message)
    {
        var backend = new JobBackend
        {
            OnPost = (request, _) =>
            {
                Assert.Equal($"{BackfillsPath}/{JobId:D}/cancel", request.RequestUri!.AbsolutePath);
                Assert.Null(request.Content);
                return Task.FromResult(Json(HttpStatusCode.OK, BacktestAdminJson.Backfill(JobId, status)));
            },
            BackfillDetail = Ok(BacktestAdminJson.Backfill(JobId, "running")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync($"{PageUrl}?backfill={JobId:D}");
        var pageHtml = await page.Content.ReadAsStringAsync();
        Assert.Contains("handler=CancelBackfill", pageHtml, StringComparison.Ordinal);
        Assert.Contains("Candles that are already stored remain stored", pageHtml, StringComparison.Ordinal);
        Assert.Contains(">300 / 1440<", pageHtml, StringComparison.Ordinal);

        using var post = await client.PostAsync($"{PageUrl}?handler=CancelBackfill", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = AntiforgeryToken(pageHtml),
                ["job_id"] = JobId.ToString("D"),
            }));
        Assert.Equal(HttpStatusCode.Redirect, post.StatusCode);
        using var result = await client.GetAsync(post.Headers.Location!.OriginalString);

        var html = await result.Content.ReadAsStringAsync();
        Assert.Contains(message, html, StringComparison.Ordinal);
        if (status == "running")
        {
            Assert.DoesNotContain("reported the job as cancelled", html, StringComparison.Ordinal);
        }

        Assert.Equal(1, backend.PostCount);
    }

    [Theory]
    [InlineData(HttpStatusCode.BadGateway, "The backend admin API returned an unexpected response.")]
    [InlineData(HttpStatusCode.OK, "The backend returned an invalid response.")]
    public async Task UncertainCancelPointsToStatusPageNotToStartForm(HttpStatusCode postStatus, string cause)
    {
        var backend = new JobBackend
        {
            OnPost = (_, _) => Task.FromResult(Json(postStatus, """{"raw-backend-text":true}""")),
            BackfillDetail = Ok(BacktestAdminJson.Backfill(JobId, "running")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync($"{PageUrl}?backfill={JobId:D}");

        using var post = await client.PostAsync($"{PageUrl}?handler=CancelBackfill", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = AntiforgeryToken(await page.Content.ReadAsStringAsync()),
                ["job_id"] = JobId.ToString("D"),
            }));

        Assert.Equal(HttpStatusCode.OK, post.StatusCode);
        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains(cause + " The outcome of the cancellation request is unknown", html, StringComparison.Ordinal);
        Assert.DoesNotContain("raw-backend-text", html, StringComparison.Ordinal);
        Assert.DoesNotContain("resubmit this form", html, StringComparison.Ordinal);
        Assert.DoesNotContain("check the status of this job", html, StringComparison.Ordinal);
        Assert.Contains("only if the job is still queued or running", html, StringComparison.Ordinal);
        var statusLink = Regex.Match(html, """<a [^>]*>open the job status page</a>""", RegexOptions.CultureInvariant);
        Assert.True(statusLink.Success);
        Assert.Contains($"?backfill={JobId:D}\"", statusLink.Value, StringComparison.Ordinal);
        Assert.DoesNotContain("outcome=", statusLink.Value, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);

        // The status page offers cancellation again only while the job is still active.
        using var status = await client.GetAsync($"{PageUrl}?backfill={JobId:D}");
        Assert.Contains("handler=CancelBackfill", await status.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Theory]
    [InlineData("Backfill", "502")]
    [InlineData("Backfill", "timeout")]
    [InlineData("Backtest", "502")]
    [InlineData("Backtest", "timeout")]
    public async Task UncertainStartWithMissingEndpointKeepsRequestWithoutResubmitInstruction(
        string kind, string recheckFailure)
    {
        var listState = "ok";
        var prefix = kind.ToLowerInvariant();
        Func<HttpResponseMessage> list = () => listState switch
        {
            "missing" => NotFound()(),
            "502" => Json(HttpStatusCode.BadGateway, """{"detail":"raw-gateway-text"}"""),
            "timeout" => throw new TaskCanceledException("test list timeout"),
            _ => Json(HttpStatusCode.OK, "[]"),
        };
        var backend = new JobBackend
        {
            BackfillList = kind == "Backfill" ? list : Ok("[]"),
            BacktestList = kind == "Backtest" ? list : Ok("[]"),
            OnPost = (_, _) =>
            {
                // The start may have been stored before the gateway failed and the endpoint disappeared.
                listState = "missing";
                return Task.FromResult(Json(HttpStatusCode.BadGateway, """{"detail":"raw-gateway-text"}"""));
            },
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);
        var form = kind == "Backfill"
            ? BackfillForm(await page.Content.ReadAsStringAsync())
            : BacktestForm(await page.Content.ReadAsStringAsync());

        using var post = await client.PostAsync($"{PageUrl}?handler=Start{kind}", form);

        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains("The outcome is unknown", html, StringComparison.Ordinal);
        Assert.Contains("check the status of this job (opens in a new tab)", html, StringComparison.Ordinal);
        Assert.Contains("cannot be sent again now", html, StringComparison.Ordinal);
        Assert.DoesNotContain("resubmit this form", html, StringComparison.Ordinal);
        Assert.DoesNotContain($"handler=Start{kind}", html, StringComparison.Ordinal);
        Assert.Contains($"handler=Recheck{kind}", html, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.JobId\" value=\"{JobId:D}\"", html, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.Market\" value=\"BTC-EUR\"", html, StringComparison.Ordinal);
        if (kind == "Backtest")
        {
            Assert.Contains("name=\"backtest.StartingCash\" value=\"1000.123456789012345678901234567890\"",
                html, StringComparison.Ordinal);
        }

        Assert.DoesNotContain("raw-gateway-text", html, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);

        // Rechecking keeps the same request without a mutation (404 → 502/timeout → 200); only a successful
        // list read releases the start form.
        using var stillMissing = await client.PostAsync($"{PageUrl}?handler=Recheck{kind}",
            kind == "Backfill" ? BackfillForm(html) : BacktestForm(html));
        var stillMissingHtml = await stillMissing.Content.ReadAsStringAsync();
        Assert.Contains("nothing was sent to start a job", stillMissingHtml, StringComparison.Ordinal);
        Assert.Contains($"handler=Recheck{kind}", stillMissingHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("resubmit this form", stillMissingHtml, StringComparison.Ordinal);

        listState = recheckFailure;
        using var failed = await client.PostAsync($"{PageUrl}?handler=Recheck{kind}",
            kind == "Backfill" ? BackfillForm(stillMissingHtml) : BacktestForm(stillMissingHtml));
        Assert.Equal(HttpStatusCode.OK, failed.StatusCode);
        var failedHtml = await failed.Content.ReadAsStringAsync();
        Assert.Contains("cannot be sent again now", failedHtml, StringComparison.Ordinal);
        Assert.Contains($"Starting a {prefix} is blocked until the job list can be read again.", failedHtml, StringComparison.Ordinal);
        Assert.DoesNotContain($"handler=Start{kind}", failedHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("resubmit this form", failedHtml, StringComparison.Ordinal);
        Assert.Contains($"handler=Recheck{kind}", failedHtml, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.JobId\" value=\"{JobId:D}\"", failedHtml, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.Market\" value=\"BTC-EUR\"", failedHtml, StringComparison.Ordinal);
        Assert.DoesNotContain("raw-gateway-text", failedHtml, StringComparison.Ordinal);

        listState = "ok";
        using var available = await client.PostAsync($"{PageUrl}?handler=Recheck{kind}",
            kind == "Backfill" ? BackfillForm(failedHtml) : BacktestForm(failedHtml));
        var availableHtml = await available.Content.ReadAsStringAsync();
        Assert.Contains($"handler=Start{kind}", availableHtml, StringComparison.Ordinal);
        Assert.Contains("resubmit this form with the same job ID and input", availableHtml, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.JobId\" value=\"{JobId:D}\"", availableHtml, StringComparison.Ordinal);
        Assert.Contains($"name=\"{prefix}.Market\" value=\"BTC-EUR\"", availableHtml, StringComparison.Ordinal);
        Assert.Equal(1, backend.PostCount);
    }

    [Fact]
    public async Task SucceededBackfillIsNotPresentedAsGapFreeAndOffersNoCancel()
    {
        var backend = new JobBackend { BackfillDetail = Ok(BacktestAdminJson.Backfill(JobId, "succeeded")) };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var page = await client.GetAsync($"{PageUrl}?backfill={JobId:D}");

        var html = await page.Content.ReadAsStringAsync();
        Assert.Contains("does not mean the dataset is free of gaps", html, StringComparison.Ordinal);
        Assert.DoesNotContain("handler=CancelBackfill", html, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("no_candles", "no stored bitvavo_history candles")]
    [InlineData("incomplete_candle_series", "have gaps")]
    [InlineData("interrupted", "it is not resumed")]
    public async Task FailedBacktestExplainsErrorAndShowsNoReport(string code, string explanation)
    {
        var backend = new JobBackend
        {
            BacktestDetail = Ok(BacktestAdminJson.BacktestDetail(
                JobId, status: "failed", errorCode: $"\"{code}\"", report: "null")),
        };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var page = await client.GetAsync($"{PageUrl}?backtest={JobId:D}");

        var html = await page.Content.ReadAsStringAsync();
        Assert.Contains(explanation, html, StringComparison.Ordinal);
        Assert.DoesNotContain("aria-label=\"Backtest report\"", html, StringComparison.Ordinal);
        Assert.DoesNotContain("Final equity", html, StringComparison.Ordinal);
        Assert.DoesNotContain("There is no progress indicator", html, StringComparison.Ordinal);
    }

    [Fact]
    public async Task SucceededReportKeepsPrecisionAndShowsMissingRatiosAsNotAvailable()
    {
        var backend = new JobBackend { BacktestDetail = Ok(BacktestAdminJson.BacktestDetail(JobId)) };
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        await LoginAsync(client);

        using var page = await client.GetAsync($"{PageUrl}?backtest={JobId:D}");

        var html = WebUtility.HtmlDecode(await page.Content.ReadAsStringAsync());
        Assert.Contains($"{BacktestAdminJson.PreciseFinalEquity} EUR", html, StringComparison.Ordinal);
        Assert.Contains("not a prediction of future profit", html, StringComparison.Ordinal);
        Assert.Contains("<th scope=\"row\">Win rate (fraction)</th><td>Not available</td>", html, StringComparison.Ordinal);
        Assert.Contains("<th scope=\"row\">Profit factor</th><td>Not available</td>", html, StringComparison.Ordinal);
        Assert.Contains("<th scope=\"row\">Average trade PnL</th><td>Not available</td>", html, StringComparison.Ordinal);
        Assert.Contains("it was not closed and is not a closed trade", html, StringComparison.Ordinal);
        Assert.Contains("<th scope=\"row\">Unrealized PnL</th><td>-0 EUR</td>", html, StringComparison.Ordinal);
        Assert.Contains("ema_trend_rsi 1.0.0", html, StringComparison.Ordinal);
        Assert.Contains("static_simulation", html, StringComparison.Ordinal);
        Assert.DoesNotContain("strategy_config", html, StringComparison.Ordinal);
    }

    private static FormUrlEncodedContent BackfillForm(string html) => new(new Dictionary<string, string>
    {
        ["__RequestVerificationToken"] = AntiforgeryToken(html),
        ["backfill.JobId"] = JobId.ToString("D"),
        ["backfill.Market"] = "BTC-EUR",
        ["backfill.Timeframe"] = "1m",
        ["backfill.Start"] = "2026-01-01T00:00",
        ["backfill.End"] = "2026-01-02T00:00",
    });

    private static FormUrlEncodedContent BacktestForm(string html, params (string Name, string Value)[] overrides)
    {
        var values = new Dictionary<string, string>
        {
            ["__RequestVerificationToken"] = AntiforgeryToken(html),
            ["backtest.JobId"] = JobId.ToString("D"),
            ["backtest.Market"] = "BTC-EUR",
            ["backtest.Start"] = "2026-01-01T00:00",
            ["backtest.End"] = "2026-01-01T12:30",
            ["backtest.StartingCash"] = "1000.123456789012345678901234567890",
            ["backtest.DesiredQuantity"] = "0.01",
            ["backtest.PriceStep"] = "0.01",
            ["backtest.QuantityStep"] = "0.00000001",
            ["backtest.MinimumBaseQuantity"] = "0.0001",
            ["backtest.MinimumQuoteNotional"] = "5",
            ["backtest.TakerFeeRate"] = "0.0025",
            ["backtest.SpreadFraction"] = "0.0005",
            ["backtest.SlippageFraction"] = "0.0002",
            ["actor"] = "untrusted-form-value",
            ["backtest.Actor"] = "untrusted-form-value",
        };
        foreach (var (name, value) in overrides)
        {
            values[name] = value;
        }

        return new FormUrlEncodedContent(values);
    }

    private static Func<HttpResponseMessage> Ok(string body) => () => Json(HttpStatusCode.OK, body);

    private static Func<HttpResponseMessage> NotFound() =>
        () => Json(HttpStatusCode.NotFound, """{"detail":"Not Found"}""");

    private static HttpResponseMessage Json(HttpStatusCode status, string body) => StubHttpHandler.JsonResponse(status, body);

    private static string AntiforgeryToken(string html)
    {
        var match = Regex.Match(html,
            """<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"[^>]*>""",
            RegexOptions.CultureInvariant);
        Assert.True(match.Success);
        return WebUtility.HtmlDecode(match.Groups[1].Value);
    }

    private static string RefreshHref(string html)
    {
        var match = Regex.Match(html, """<a href="([^"]*)">Refresh</a>""", RegexOptions.CultureInvariant);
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

    private static WebApplicationFactory<Program> CreateFactory(JobBackend backend, bool enabled = true)
    {
        var hash = new PasswordHasher<string>().HashPassword(Username, Password);
        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Development");
            builder.UseSetting("Backend:BaseUrl", "https://backend.test/");
            builder.UseSetting("PaperTrading:Enabled", "true");
            builder.UseSetting("PaperTrading:OperatorUsername", Username);
            builder.UseSetting("PaperTrading:OperatorPasswordHash", hash);
            builder.UseSetting("PaperTrading:BackendOperatorToken", PaperToken);
            builder.UseSetting("BackendEvents:Enabled", "false");
            builder.UseSetting("BackendEvents:Token", "");
            builder.UseSetting("RuntimeAdmin:Enabled", enabled.ToString());
            builder.UseSetting("RuntimeAdmin:BackendToken", Token);

            builder.ConfigureTestServices(services =>
            {
                services.AddHttpClient<BackendApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                if (enabled)
                {
                    services.AddHttpClient<BacktestAdminApiClient>()
                        .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                }
            });
        });
    }

    // Fake TASK-023/TASK-024A backend: lists answer empty by default, details and POSTs are configurable.
    private sealed class JobBackend : HttpMessageHandler
    {
        private int postCount;

        public ConcurrentQueue<Uri> Requests { get; } = new();
        public int PostCount => Volatile.Read(ref postCount);
        public Func<HttpResponseMessage> BackfillList { get; init; } = Ok("[]");
        public Func<HttpResponseMessage> BacktestList { get; init; } = Ok("[]");
        public Func<HttpResponseMessage> BackfillDetail { get; init; } = NotFound();
        public Func<HttpResponseMessage> BacktestDetail { get; init; } = NotFound();
        public Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> OnPost { get; init; } =
            (_, _) => throw new InvalidOperationException("Unexpected backend mutation.");

        protected override Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var path = request.RequestUri!.AbsolutePath;
            if (!path.StartsWith("/api/v1/admin/", StringComparison.Ordinal))
            {
                return Task.FromResult(Json(HttpStatusCode.NotFound, "{}"));
            }

            Requests.Enqueue(request.RequestUri);
            Assert.Equal(Token, request.Headers.Authorization?.Parameter);
            if (request.Method == HttpMethod.Post)
            {
                Interlocked.Increment(ref postCount);
                return OnPost(request, cancellationToken);
            }

            Assert.Equal(HttpMethod.Get, request.Method);
            return Task.FromResult(path switch
            {
                BackfillsPath => BackfillList(),
                BacktestsPath => BacktestList(),
                _ when path.StartsWith(BackfillsPath + "/", StringComparison.Ordinal) => BackfillDetail(),
                _ => BacktestDetail(),
            });
        }
    }

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }
}
