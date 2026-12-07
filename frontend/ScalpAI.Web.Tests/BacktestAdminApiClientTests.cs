using System.Globalization;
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

public sealed class BacktestAdminApiClientTests
{
    private const string Token = "backtest-admin-test-token-not-a-real-credential";
    private const string Actor = "operator@example.test";
    private const string BackfillsPath = "/api/v1/admin/candle-backfills";
    private const string BacktestsPath = "/api/v1/admin/backtests";
    private static readonly Guid JobId = Guid.Parse("3f2b8c1e-5d4a-4c7b-9e2f-1a2b3c4d5e6f");
    private static readonly DateTimeOffset Start = new(2026, 1, 1, 0, 0, 0, TimeSpan.Zero);
    private static readonly DateTimeOffset End = new(2026, 1, 2, 0, 0, 0, TimeSpan.Zero);

    [Theory]
    [InlineData(HttpStatusCode.Accepted, true)]
    [InlineData(HttpStatusCode.OK, false)]
    public async Task StartBackfillPostsExactBodyOnceUnderNonEnglishCulture(HttpStatusCode status, bool created)
    {
        using var culture = new CultureScope("th-TH");
        using var handler = new StubHandler(async (request, cancellationToken) =>
        {
            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.Equal(BackfillsPath, request.RequestUri!.AbsolutePath);
            Assert.Equal("Bearer", request.Headers.Authorization!.Scheme);
            Assert.Equal(Token, request.Headers.Authorization.Parameter);
            using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            var root = body.RootElement;
            Assert.Equal(
                new[] { "job_id", "market", "timeframe", "start", "end", "actor" },
                root.EnumerateObject().Select(property => property.Name));
            Assert.Equal(JobId.ToString("D"), root.GetProperty("job_id").GetString());
            Assert.Equal("BTC-EUR", root.GetProperty("market").GetString());
            Assert.Equal("5m", root.GetProperty("timeframe").GetString());
            Assert.Equal("2026-01-01T00:00:00Z", root.GetProperty("start").GetString());
            Assert.Equal("2026-01-02T00:00:00Z", root.GetProperty("end").GetString());
            Assert.Equal(Actor, root.GetProperty("actor").GetString());
            return JsonResponse(status, BacktestAdminJson.Backfill(JobId, "queued", timeframe: "5m"));
        });
        using var http = Http(handler);

        var result = await Client(http).StartBackfillAsync(
            JobId, "BTC-EUR", "5m", Start, End, Actor, CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(created, result.Created);
        Assert.Equal(JobId, result.Value!.Id);
        Assert.Equal(1, handler.CallCount);
    }

    [Theory]
    [InlineData(HttpStatusCode.Accepted, true)]
    [InlineData(HttpStatusCode.OK, false)]
    public async Task StartBacktestKeepsExactDecimalStringsUnderNonEnglishCulture(HttpStatusCode status, bool created)
    {
        using var culture = new CultureScope("nl-NL");
        const string cash = "1000.123456789012345678901234567890123456789";
        const string quantity = "1E-8";
        using var handler = new StubHandler(async (request, cancellationToken) =>
        {
            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.Equal(BacktestsPath, request.RequestUri!.AbsolutePath);
            Assert.Equal(Token, request.Headers.Authorization?.Parameter);
            using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            var root = body.RootElement;
            Assert.Equal(
                new[]
                {
                    "job_id", "market", "timeframe", "start", "end", "starting_cash", "desired_quantity",
                    "assumptions", "actor",
                },
                root.EnumerateObject().Select(property => property.Name));
            Assert.Equal("1m", root.GetProperty("timeframe").GetString());
            Assert.Equal("2026-01-01T00:00:00Z", root.GetProperty("start").GetString());
            Assert.Equal(JsonValueKind.String, root.GetProperty("starting_cash").ValueKind);
            Assert.Equal(cash, root.GetProperty("starting_cash").GetString());
            Assert.Equal(quantity, root.GetProperty("desired_quantity").GetString());
            var assumptions = root.GetProperty("assumptions");
            Assert.Equal(
                new Dictionary<string, string>
                {
                    ["price_step"] = "0.01",
                    ["quantity_step"] = "0.00000001",
                    ["minimum_base_quantity"] = "0.0001",
                    ["minimum_quote_notional"] = "5",
                    ["taker_fee_rate"] = "0.0025",
                    ["spread_fraction"] = "0.0005",
                    ["slippage_fraction"] = "0.0002",
                },
                assumptions.EnumerateObject().ToDictionary(item => item.Name, item => item.Value.GetString()!));
            Assert.Equal(Actor, root.GetProperty("actor").GetString());
            return JsonResponse(status, BacktestAdminJson.BacktestJob(JobId, "queued"));
        });
        using var http = Http(handler);

        var result = await Client(http).StartBacktestAsync(
            JobId, "BTC-EUR", Start, End, cash, quantity,
            "0.01", "0.00000001", "0.0001", "5", "0.0025", "0.0005", "0.0002",
            Actor, CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Equal(created, result.Created);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task CancelPostsWithoutBodyToJobPath()
    {
        using var handler = new StubHandler((request, _) =>
        {
            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.Equal($"{BackfillsPath}/{JobId:D}/cancel", request.RequestUri!.AbsolutePath);
            Assert.Null(request.Content);
            Assert.Equal(Token, request.Headers.Authorization?.Parameter);
            return Task.FromResult(JsonResponse(HttpStatusCode.OK, BacktestAdminJson.Backfill(JobId, "running")));
        });
        using var http = Http(handler);

        var result = await Client(http).CancelBackfillAsync(JobId, CancellationToken.None);

        Assert.Equal("running", result.Value?.Status);
        Assert.False(result.Created);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task CancelDoesNotTreatAcceptedAsSuccess()
    {
        using var handler = Respond(HttpStatusCode.Accepted, BacktestAdminJson.Backfill(JobId, "running"));
        using var http = Http(handler);

        var result = await Client(http).CancelBackfillAsync(JobId, CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.UnexpectedStatus, result.Error?.Kind);
    }

    [Fact]
    public async Task ListsUseFixedLimitAndAcceptEmptyLists()
    {
        using var handler = new StubHandler((request, _) =>
        {
            Assert.Equal(HttpMethod.Get, request.Method);
            Assert.Equal("?limit=20", request.RequestUri!.Query);
            return Task.FromResult(JsonResponse(HttpStatusCode.OK, "[]"));
        });
        using var http = Http(handler);
        var client = Client(http);

        var backfills = await client.ListBackfillsAsync(CancellationToken.None);
        var backtests = await client.ListBacktestsAsync(CancellationToken.None);

        Assert.Empty(backfills.Value!);
        Assert.Empty(backtests.Value!);
        Assert.Equal(2, handler.CallCount);
    }

    [Theory]
    [InlineData(true, """{"detail":"Not Found"}""", AdminJobErrorKind.EndpointUnavailable)]
    [InlineData(true, """{"detail":{"code":"unknown_job"}}""", AdminJobErrorKind.EndpointUnavailable)]
    [InlineData(false, """{"detail":"Not Found"}""", AdminJobErrorKind.EndpointUnavailable)]
    [InlineData(false, """{"detail":{"code":"unknown_job"}}""", AdminJobErrorKind.UnknownJob)]
    public async Task DistinguishesMissingEndpointFromUnknownJob(bool list, string body, AdminJobErrorKind kind)
    {
        using var handler = Respond(HttpStatusCode.NotFound, body);
        using var http = Http(handler);
        var client = Client(http);

        var error = list
            ? (await client.ListBacktestsAsync(CancellationToken.None)).Error
            : (await client.GetBacktestAsync(JobId, CancellationToken.None)).Error;

        Assert.Equal(kind, error?.Kind);
        Assert.False(error!.IsUncertain);
    }

    [Theory]
    [InlineData(HttpStatusCode.Unauthorized, "job_id_conflict", AdminJobErrorKind.Unauthorized, null, false)]
    [InlineData(HttpStatusCode.Conflict, "job_id_conflict", AdminJobErrorKind.Conflict, "job_id_conflict", false)]
    [InlineData(HttpStatusCode.Conflict, "backtest_in_progress", AdminJobErrorKind.Conflict, "backtest_in_progress", false)]
    [InlineData(HttpStatusCode.Conflict, "backfill_in_progress", AdminJobErrorKind.Conflict, null, false)]
    [InlineData(HttpStatusCode.UnprocessableEntity, "invalid_request", AdminJobErrorKind.Unprocessable, "invalid_request", false)]
    [InlineData(HttpStatusCode.UnprocessableEntity, "warmup_out_of_range", AdminJobErrorKind.Unprocessable, "warmup_out_of_range", false)]
    [InlineData(HttpStatusCode.UnprocessableEntity, "Traceback: secret detail", AdminJobErrorKind.Unprocessable, null, false)]
    [InlineData(HttpStatusCode.ServiceUnavailable, "store_unavailable", AdminJobErrorKind.Unavailable, "store_unavailable", false)]
    // A 503 without a known backend code may come from a gateway after the job was stored.
    [InlineData(HttpStatusCode.ServiceUnavailable, "backfill_store_unavailable", AdminJobErrorKind.Unavailable, null, true)]
    [InlineData(HttpStatusCode.InternalServerError, "store_unavailable", AdminJobErrorKind.UnexpectedStatus, null, true)]
    [InlineData(HttpStatusCode.BadGateway, "store_unavailable", AdminJobErrorKind.UnexpectedStatus, null, true)]
    [InlineData(HttpStatusCode.GatewayTimeout, "store_unavailable", AdminJobErrorKind.UnexpectedStatus, null, true)]
    public async Task StartBacktestMapsOnlyWhitelistedCodes(
        HttpStatusCode status, string code, AdminJobErrorKind kind, string? expectedCode, bool uncertain)
    {
        using var handler = Respond(status, """{"detail":{"code":""" + JsonSerializer.Serialize(code) + "}}");
        using var http = Http(handler);

        var result = await StartBacktest(Client(http));

        Assert.Equal(kind, result.Error?.Kind);
        Assert.Equal(expectedCode, result.Error!.Code);
        Assert.Equal(uncertain, result.Error.IsUncertain);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task UnexpectedStatusOnStartBackfillAndCancelIsUncertain()
    {
        using var handler = Respond(HttpStatusCode.BadGateway, "{}");
        using var http = Http(handler);
        var client = Client(http);

        var start = await client.StartBackfillAsync(JobId, "BTC-EUR", "1m", Start, End, Actor, CancellationToken.None);
        var cancel = await client.CancelBackfillAsync(JobId, CancellationToken.None);
        var read = await client.GetBackfillAsync(JobId, CancellationToken.None);

        Assert.True(start.Error!.IsUncertain);
        Assert.True(cancel.Error!.IsUncertain);
        Assert.Equal(AdminJobErrorKind.UnexpectedStatus, read.Error?.Kind);
        Assert.False(read.Error!.IsUncertain);
        Assert.Equal(3, handler.CallCount);
    }

    [Theory]
    [InlineData(HttpStatusCode.Conflict, "backfill_in_progress", "backfill_in_progress")]
    [InlineData(HttpStatusCode.Conflict, "backtest_in_progress", null)]
    [InlineData(HttpStatusCode.UnprocessableEntity, "warmup_out_of_range", null)]
    [InlineData(HttpStatusCode.UnprocessableEntity, "end_not_finalizable", "end_not_finalizable")]
    [InlineData(HttpStatusCode.ServiceUnavailable, "backfill_store_unavailable", "backfill_store_unavailable")]
    public async Task StartBackfillMapsOnlyItsOwnCodes(HttpStatusCode status, string code, string? expectedCode)
    {
        using var handler = Respond(status, """{"detail":{"code":""" + JsonSerializer.Serialize(code) + "}}");
        using var http = Http(handler);

        var result = await Client(http).StartBackfillAsync(
            JobId, "BTC-EUR", "1m", Start, End, Actor, CancellationToken.None);

        Assert.Equal(expectedCode, result.Error?.Code);
    }

    [Fact]
    public async Task FastApiValidationListBodyHasNoCode()
    {
        using var handler = Respond(HttpStatusCode.UnprocessableEntity, """{"detail":[{"loc":["body"],"msg":"x"}]}""");
        using var http = Http(handler);

        var result = await Client(http).StartBackfillAsync(
            JobId, "BTC-EUR", "1m", Start, End, Actor, CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.Unprocessable, result.Error?.Kind);
        Assert.Null(result.Error!.Code);
    }

    [Fact]
    public async Task RedirectIsNotFollowed()
    {
        using var handler = new StubHandler((_, _) =>
        {
            var response = new HttpResponseMessage(HttpStatusCode.Found);
            response.Headers.Location = new Uri("https://elsewhere.invalid/");
            return Task.FromResult(response);
        });
        using var http = Http(handler);

        var result = await Client(http).ListBackfillsAsync(CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.UnexpectedStatus, result.Error?.Kind);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task ConnectionFailureOnStartIsUncertainAndNotRetried()
    {
        using var handler = new StubHandler((_, _) => throw new HttpRequestException("offline"));
        using var http = Http(handler);

        var result = await StartBacktest(Client(http));

        Assert.Equal(AdminJobErrorKind.ConnectionFailed, result.Error?.Kind);
        Assert.True(result.Error!.IsUncertain);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task TimeoutOnCancelIsUncertain()
    {
        using var handler = new StubHandler(async (_, cancellationToken) =>
        {
            await Task.Delay(Timeout.Infinite, cancellationToken);
            throw new InvalidOperationException("unreachable");
        });
        using var http = Http(handler);
        http.Timeout = TimeSpan.FromMilliseconds(50);

        var result = await Client(http).CancelBackfillAsync(JobId, CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.Timeout, result.Error?.Kind);
        Assert.True(result.Error!.IsUncertain);
        Assert.Equal(1, handler.CallCount);
    }

    [Fact]
    public async Task StartResponseForAnotherJobIsUncertainInvalidResponse()
    {
        using var handler = Respond(HttpStatusCode.Accepted, BacktestAdminJson.BacktestJob(Guid.NewGuid(), "queued"));
        using var http = Http(handler);

        var result = await StartBacktest(Client(http));

        Assert.Equal(AdminJobErrorKind.InvalidResponse, result.Error?.Kind);
        Assert.True(result.Error!.IsUncertain);
    }

    [Fact]
    public async Task ReadFailureIsNotUncertain()
    {
        using var handler = new StubHandler((_, _) => throw new HttpRequestException("offline"));
        using var http = Http(handler);

        var result = await Client(http).GetBackfillAsync(JobId, CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.ConnectionFailed, result.Error?.Kind);
        Assert.False(result.Error!.IsUncertain);
    }

    [Fact]
    public async Task SucceededDetailKeepsExactDecimalsAndMissingRatios()
    {
        using var handler = Respond(HttpStatusCode.OK, BacktestAdminJson.BacktestDetail(JobId));
        using var http = Http(handler);

        var result = await Client(http).GetBacktestAsync(JobId, CancellationToken.None);

        Assert.True(result.IsSuccess);
        var report = result.Value!.Report!;
        Assert.Equal(BacktestAdminJson.PreciseFinalEquity, report.Financials.FinalEquity);
        Assert.Equal("-0", report.Financials.UnrealizedPnl);
        Assert.Equal("EUR", report.Config.QuoteAsset);
        Assert.Null(report.Trades.WinRate);
        Assert.Null(report.Trades.ProfitFactor);
        Assert.True(report.Financials.OpenPositionValued);
    }

    [Theory]
    [InlineData("failed_with_report")]
    [InlineData("succeeded_without_report")]
    [InlineData("unknown_nested_field")]
    [InlineData("non_utc_timestamp")]
    [InlineData("float_amount")]
    [InlineData("unknown_status")]
    [InlineData("unknown_error_code")]
    public async Task RejectsInconsistentDetail(string variant)
    {
        var json = variant switch
        {
            "failed_with_report" => BacktestAdminJson.BacktestDetail(JobId, status: "failed", errorCode: "\"no_candles\""),
            "succeeded_without_report" => BacktestAdminJson.BacktestDetail(JobId, report: "null"),
            "unknown_error_code" => BacktestAdminJson.BacktestDetail(
                JobId, status: "failed", errorCode: "\"backend_new_code\"", report: "null"),
            "unknown_nested_field" => BacktestAdminJson.BacktestDetail(JobId).Replace(
                "\"open_position_valued\":true", "\"open_position_valued\":true,\"extra\":1", StringComparison.Ordinal),
            "non_utc_timestamp" => BacktestAdminJson.BacktestDetail(JobId).Replace(
                "\"created_at\":\"2026-01-03T00:00:00Z\"", "\"created_at\":\"2026-01-03T01:00:00+01:00\"",
                StringComparison.Ordinal),
            "float_amount" => BacktestAdminJson.BacktestDetail(JobId).Replace(
                "\"total_fees_paid\":\"1.25\"", "\"total_fees_paid\":1.25", StringComparison.Ordinal),
            _ => BacktestAdminJson.BacktestDetail(JobId, status: "cancelled", report: "null", reportAvailable: false),
        };
        Assert.NotEqual(BacktestAdminJson.BacktestDetail(JobId), json);
        using var handler = Respond(HttpStatusCode.OK, json);
        using var http = Http(handler);

        var result = await Client(http).GetBacktestAsync(JobId, CancellationToken.None);

        Assert.Equal(AdminJobErrorKind.InvalidResponse, result.Error?.Kind);
        Assert.False(result.Error!.IsUncertain);
    }

    [Theory]
    [InlineData("\"no_progress\"", true)]
    [InlineData("\"interrupted\"", true)]
    [InlineData("\"no_candles\"", false)]
    [InlineData("\"backend_new_code\"", false)]
    public async Task BackfillErrorCodesAreWhitelisted(string errorCode, bool valid)
    {
        using var handler = Respond(HttpStatusCode.OK, BacktestAdminJson.Backfill(JobId, "failed", errorCode: errorCode));
        using var http = Http(handler);

        var result = await Client(http).GetBackfillAsync(JobId, CancellationToken.None);

        Assert.Equal(valid, result.IsSuccess);
        if (!valid)
        {
            Assert.Equal(AdminJobErrorKind.InvalidResponse, result.Error?.Kind);
        }
    }

    [Fact]
    public async Task LogsFixedMetadataOnly()
    {
        var logger = new CapturingLogger<BacktestAdminApiClient>();
        using var handler = Respond(HttpStatusCode.UnprocessableEntity, """{"detail":{"code":"body-secret-text"}}""");
        using var http = Http(handler);

        await StartBacktest(Client(http, logger));

        var entry = Assert.Single(logger.Entries);
        Assert.Contains("backtest.start", entry.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(Token, entry.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("body-secret-text", entry.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("BTC-EUR", entry.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(JobId.ToString("D"), entry.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("0,0025", Actor)]
    [InlineData(" 0.0025", Actor)]
    [InlineData("", Actor)]
    [InlineData("0.0025", "invalid actor")]
    public async Task LocallyInvalidStartThrowsWithoutCall(string fee, string actor)
    {
        using var handler = Respond(HttpStatusCode.Accepted, BacktestAdminJson.BacktestJob(JobId, "queued"));
        using var http = Http(handler);

        await Assert.ThrowsAsync<ArgumentException>(() => Client(http).StartBacktestAsync(
            JobId, "BTC-EUR", Start, End, "1000", "0.01",
            "0.01", "0.00000001", "0.0001", "5", fee, "0.0005", "0.0002", actor, CancellationToken.None));
        Assert.Equal(0, handler.CallCount);
    }

    private static Task<AdminJobResult<BacktestJobResponse>> StartBacktest(BacktestAdminApiClient client) =>
        client.StartBacktestAsync(
            JobId, "BTC-EUR", Start, End, "1000", "0.01",
            "0.01", "0.00000001", "0.0001", "5", "0.0025", "0.0005", "0.0002", Actor, CancellationToken.None);

    private static HttpClient Http(HttpMessageHandler handler) =>
        new(handler, disposeHandler: false) { BaseAddress = new Uri("https://backtests.invalid/") };

    private static BacktestAdminApiClient Client(HttpClient http, ILogger<BacktestAdminApiClient>? logger = null) =>
        new(http, Options.Create(new RuntimeAdminOptions { Enabled = true, BackendToken = Token }),
            logger ?? NullLogger<BacktestAdminApiClient>.Instance);

    private static StubHandler Respond(HttpStatusCode status, string body) =>
        new((_, _) => Task.FromResult(JsonResponse(status, body)));

    private static HttpResponseMessage JsonResponse(HttpStatusCode status, string body) =>
        new(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };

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

    private sealed class CultureScope : IDisposable
    {
        private readonly CultureInfo culture = CultureInfo.CurrentCulture;
        private readonly CultureInfo uiCulture = CultureInfo.CurrentUICulture;

        public CultureScope(string name)
        {
            CultureInfo.CurrentCulture = CultureInfo.GetCultureInfo(name);
            CultureInfo.CurrentUICulture = CultureInfo.GetCultureInfo(name);
        }

        public void Dispose()
        {
            CultureInfo.CurrentCulture = culture;
            CultureInfo.CurrentUICulture = uiCulture;
        }
    }
}

// Wire-format fixtures matching the TASK-023 and TASK-024A backend responses.
internal static class BacktestAdminJson
{
    public const string PreciseFinalEquity = "1012.3456789012345678901234567890123456789";

    public static string Backfill(Guid id, string status, string timeframe = "1m", string errorCode = "null") =>
        $$"""
        {"id":"{{id:D}}","market":"BTC-EUR","timeframe":"{{timeframe}}","source":"bitvavo_history",
         "range_start":"2026-01-01T00:00:00Z","range_end":"2026-01-02T00:00:00Z","status":"{{status}}",
         "cursor":"2026-01-01T05:00:00Z","fetched_count":300,"inserted_count":290,"duplicate_count":5,
         "rejected_count":1,"out_of_window_count":4,"error_code":{{errorCode}},
         "requested_by":"operator@example.test","created_at":"2026-01-03T00:00:00Z",
         "started_at":"2026-01-03T00:00:01Z","finished_at":null,"expected_intervals":1440,"processed_intervals":300}
        """;

    public static string BacktestJob(Guid id, string status, string errorCode = "null", bool reportAvailable = false) =>
        $$"""{{{JobFields(id, status, errorCode, reportAvailable)}}}""";

    public static string BacktestDetail(
        Guid id, string status = "succeeded", string errorCode = "null", string? report = null,
        bool? reportAvailable = null)
    {
        report ??= Report();
        var available = reportAvailable ?? report != "null";
        return $$"""{{{JobFields(id, status, errorCode, available)}},"report":{{report}}}""";
    }

    private static string JobFields(Guid id, string status, string errorCode, bool reportAvailable) =>
        $$"""
        "id":"{{id:D}}","market":"BTC-EUR","timeframe":"1m","source":"bitvavo_history",
        "range_start":"2026-01-01T00:00:00Z","range_end":"2026-01-02T00:00:00Z","status":"{{status}}",
        "requested_by":"operator@example.test","created_at":"2026-01-03T00:00:00Z",
        "started_at":"2026-01-03T00:00:01Z","finished_at":null,"error_code":{{errorCode}},
        "report_available":{{(reportAvailable ? "true" : "false")}}
        """;

    // Three dollar signs: the nested JSON closes with literal "}}".
    private static string Report() =>
        $$$"""
        {"config":{"instrument_id":"0b8e7f0c-1111-4222-8333-944455556666","source":"bitvavo_history",
          "timeframe":"1m","quote_asset":"EUR","start":"2026-01-01T00:00:00Z","end":"2026-01-02T00:00:00Z",
          "starting_cash":"1000.00","desired_quantity":"0.01",
          "assumptions":{"origin":"static_simulation","price_step":"0.01","quantity_step":"0.00000001",
            "minimum_base_quantity":"0.0001","minimum_quote_notional":"5","taker_fee_rate":"0.0025",
            "spread_fraction":"0.0005","slippage_fraction":"0.0002"}},
         "strategy_id":"ema_trend_rsi","strategy_version":"1.0.0",
         "strategy_config":{"rsi_min":"50","rsi_max":"70"},"signal_config":{"min_score":"0.5"},
         "indicator_settings":{"ema_periods":[9,20,50]},
         "data_start":"2025-12-31T19:50:00Z","warmup_candle_count":250,"trading_candle_count":1440,
         "financials":{"starting_cash":"1000.00","final_cash":"5.5","final_equity":"{{{PreciseFinalEquity}}}",
          "realized_pnl":"12.3456789012345678901234567890123456789","unrealized_pnl":"-0",
          "total_pnl":"12.3456789012345678901234567890123456789","total_return":"0.0123456789012345678901234567890123",
          "total_fees_paid":"1.25","open_position_valued":true,"open_position_quantity":"0.01",
          "open_position_net_value":"1006.8456789012345678901234567890123456789","open_position_entry_cost":"1005.00"},
         "trades":{"fill_count":1,"closed_trade_count":0,"winning_trade_count":0,"losing_trade_count":0,
          "break_even_trade_count":0,"win_rate":null,"gross_profit":"0","gross_loss":"0","profit_factor":null,
          "average_trade_pnl":null,"rejected_entry_count":2,
          "rejected_entries_by_reason":[{"reason":"insufficient_cash","count":2},{"reason":"quantity_below_step","count":0}]},
         "drawdown":{"max_drawdown_fraction":"0.0042","max_drawdown_amount":"4.2","peak_time":"2026-01-01T03:00:00Z",
          "trough_time":"2026-01-01T04:00:00Z","peak_equity":"1000.00","trough_equity":"995.8"}}
        """;
}
