using System.Net;
using System.Text.Json.Nodes;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Tests;

public sealed class LatestSignalsClientTests
{
    private const string Btc = "00000000-0000-4000-8000-000000000001";
    private const string Eth = "00000000-0000-4000-8000-000000000002";
    private const string Sol = "00000000-0000-4000-8000-000000000003";

    private const string Evaluation = """
        {"strategy_id":"ema_trend_rsi","strategy_version":"1.0.0","config":{"rsi_min":"50"},
         "instrument_id":"00000000-0000-4000-8000-000000000001","source":"bitvavo","timeframe":"1m",
         "candle_open_time":"2026-01-05T10:00:00Z","candle_close_time":"2026-01-05T10:01:00Z",
         "status":"evaluated","direction":"long",
         "entry_conditions":[{"name":"ema_trend","passed":true},{"name":"rsi_band","passed":true}],
         "exit_conditions":[{"name":"ema_9_below_ema_20","passed":false}],
         "exit_long":false,"reasons":[],"explanation":"All entry conditions passed."}
        """;

    private static readonly string ValidPayload = """
        {"scan_id":"00000000-0000-4000-8000-0000000000aa",
         "as_of":"2026-01-05T10:01:00Z","checked_at":"2026-01-05T10:01:12Z",
         "strategy_id":"ema_trend_rsi","strategy_version":"1.0.0",
         "items":[
          {"target":{"instrument_id":"__BTC__","source":"bitvavo","timeframe":"1m"},
           "status":"signal","reasons":[],"evaluation":__EVALUATION__,
           "signal":{"instrument_id":"__BTC__","source":"bitvavo","timeframe":"1m",
            "candle_open_time":"2026-01-05T10:00:00Z","candle_close_time":"2026-01-05T10:01:00Z",
            "signal_time":"2026-01-05T10:01:00Z","direction":"long",
            "strategy_id":"ema_trend_rsi","strategy_version":"1.0.0","strategy_config":{"rsi_min":"50"},
            "reference_entry_price":"67123.45000000","stop_loss":"66950.1","take_profit":"67470.1500000",
            "risk_per_unit":"173.35","technical_score":"72.5",
            "score_components":{"trend":"1","volume":"0.5","rsi":"0.6"},
            "supporting_indicators":[["ema_9","67100.12345678901234567890"],["rsi_14","1E-8"]],
            "signal_config":{"atr_stop_multiplier":"1.5","reward_risk_ratio":"2.0"},
            "explanation":"Trend up; <b>not html</b>."}},
          {"target":{"instrument_id":"__ETH__","source":"bitvavo","timeframe":"1m"},
           "status":"no_signal","reasons":["rsi_band"],"evaluation":__EVALUATION__,"signal":null},
          {"target":{"instrument_id":"__SOL__","source":"bitvavo","timeframe":"1m"},
           "status":"not_current","reasons":["result_too_old"],"evaluation":null,"signal":null}
         ]}
        """
        .Replace("__EVALUATION__", Evaluation, StringComparison.Ordinal)
        .Replace("__BTC__", Btc, StringComparison.Ordinal)
        .Replace("__ETH__", Eth, StringComparison.Ordinal)
        .Replace("__SOL__", Sol, StringComparison.Ordinal);

    [Fact]
    public async Task ParsesAllStatusesAndKeepsExactDecimalStrings()
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, ValidPayload);
        var client = CreateClient(handler);

        var result = await client.GetLatestSignalsAsync(CancellationToken.None);

        Assert.True(result.IsSuccess);
        var snapshot = result.Value!;
        Assert.Equal(new Uri("http://backend:8000/api/v1/signals/latest"), Assert.Single(handler.RequestUris));
        Assert.Equal(new DateTimeOffset(2026, 1, 5, 10, 1, 12, TimeSpan.Zero), snapshot.CheckedAt);
        Assert.Equal(
            new[] { LatestSignalStatuses.Signal, LatestSignalStatuses.NoSignal, LatestSignalStatuses.NotCurrent },
            snapshot.Items.Select(item => item.Status));

        var signal = snapshot.Items[0].Signal!;
        Assert.Equal("67123.45000000", signal.ReferenceEntryPrice);
        Assert.Equal("66950.1", signal.StopLoss);
        Assert.Equal("67470.1500000", signal.TakeProfit);
        Assert.Equal("72.5", signal.TechnicalScore);
        Assert.Equal("67100.12345678901234567890", signal.SupportingIndicators[0][1]);
        Assert.Equal("1E-8", signal.SupportingIndicators[1][1]);
        Assert.Equal("Trend up; <b>not html</b>.", signal.Explanation);

        Assert.Null(snapshot.Items[1].Signal);
        Assert.Equal(new[] { "rsi_band" }, snapshot.Items[1].Reasons);
        Assert.Null(snapshot.Items[2].Evaluation);
        Assert.Equal(new[] { "result_too_old" }, snapshot.Items[2].Reasons);
    }

    [Fact]
    public async Task EmptyItemsIsAValidSnapshotWithoutTargets()
    {
        var payload = Mutate(root => root["items"] = new JsonArray());
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, payload);

        var result = await CreateClient(handler).GetLatestSignalsAsync(CancellationToken.None);

        Assert.True(result.IsSuccess);
        Assert.Empty(result.Value!.Items);
    }

    public static TheoryData<string> InvalidPayloads() =>
    [
        "not json",
        "null",
        "{}",
        Mutate(root => root.Remove("items")),
        Mutate(root => root["items"] = null),
        Mutate(root => root.Remove("scan_id")),
        Mutate(root => root["strategy_id"] = null),
        Mutate(root => Item(root, 2)["status"] = "stale"),
        Mutate(root => Item(root, 0)["signal"] = null),
        Mutate(root => Item(root, 1)["signal"] = Item(root, 0)["signal"]!.DeepClone()),
        Mutate(root => Item(root, 2)["evaluation"] = Item(root, 1)["evaluation"]!.DeepClone()),
        Mutate(root => Item(root, 1)["evaluation"] = null),
        Mutate(root => Signal(root)["stop_loss"] = "NaN"),
        Mutate(root => Signal(root)["stop_loss"] = 66950.1),
        Mutate(root => Signal(root)["stop_loss"] = "66950.1\n"),
        Mutate(root => Signal(root)["reference_entry_price"] = "\u0661\u0662\u0663"),
        Mutate(root => Signal(root)["take_profit"] = "6\uFF17470.15"),
        Mutate(root => Signal(root)["supporting_indicators"] =
            new JsonArray(new JsonArray("rsi_14", "55\n"))),
        Mutate(root => Signal(root)["take_profit"] = null),
        Mutate(root => Signal(root)["direction"] = "short"),
        Mutate(root => Signal(root)["instrument_id"] = Eth),
        Mutate(root => Signal(root)["supporting_indicators"] = new JsonArray(new JsonArray("ema_9"))),
        Mutate(root => Item(root, 0)["reasons"] = null),
        Mutate(root => Item(root, 0)["target"] = null),
    ];

    [Theory]
    [MemberData(nameof(InvalidPayloads))]
    public async Task ContractViolationsAreErrorsNotEmptyLists(string payload)
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.OK, payload);

        var result = await CreateClient(handler).GetLatestSignalsAsync(CancellationToken.None);

        Assert.False(result.IsSuccess);
        Assert.Null(result.Value);
        Assert.Equal(BackendApiErrorKind.InvalidResponse, result.Error!.Kind);
    }

    [Theory]
    [InlineData("scanner_disabled")]
    [InlineData("no_scan_available")]
    [InlineData("last_scan_failed")]
    public async Task KeepsKnownScannerUnavailableCodes(string code)
    {
        using var handler = StubHttpHandler.Json(
            HttpStatusCode.ServiceUnavailable, "{\"detail\":{\"code\":\"" + code + "\"}}");

        var result = await CreateClient(handler).GetLatestSignalsAsync(CancellationToken.None);

        Assert.Equal(new BackendApiError(BackendApiErrorKind.UnexpectedStatus, 503, code), result.Error);
    }

    [Theory]
    [InlineData(HttpStatusCode.ServiceUnavailable, """{"detail":{"code":"<script>internal detail</script>"}}""")]
    [InlineData(HttpStatusCode.ServiceUnavailable, """{"detail":"Scanner unavailable"}""")]
    [InlineData(HttpStatusCode.ServiceUnavailable, "not json")]
    [InlineData(HttpStatusCode.InternalServerError, """{"detail":{"code":"scanner_disabled"}}""")]
    public async Task DropsUnknownOrUnexpectedErrorCodes(HttpStatusCode status, string body)
    {
        using var handler = StubHttpHandler.Json(status, body);

        var result = await CreateClient(handler).GetLatestSignalsAsync(CancellationToken.None);

        Assert.Equal(new BackendApiError(BackendApiErrorKind.UnexpectedStatus, (int)status), result.Error);
    }

    [Fact]
    public async Task HealthErrorsDoNotReadTheBody()
    {
        using var handler = StubHttpHandler.Json(HttpStatusCode.ServiceUnavailable, """{"detail":{"code":"scanner_disabled"}}""");

        var result = await CreateClient(handler).GetReadinessAsync(CancellationToken.None);

        Assert.Null(result.Error!.Code);
    }

    private static string Mutate(Action<JsonObject> change)
    {
        var root = JsonNode.Parse(ValidPayload)!.AsObject();
        change(root);
        return root.ToJsonString();
    }

    private static JsonObject Item(JsonObject root, int index) => root["items"]![index]!.AsObject();

    private static JsonObject Signal(JsonObject root) => Item(root, 0)["signal"]!.AsObject();

    private static BackendApiClient CreateClient(HttpMessageHandler handler) =>
        new(
            new HttpClient(handler, disposeHandler: false)
            {
                BaseAddress = new Uri("http://backend:8000/"),
                Timeout = TimeSpan.FromSeconds(5),
            },
            new CapturingLogger<BackendApiClient>());
}
