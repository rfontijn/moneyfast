using System.Globalization;
using System.Security.Claims;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Admin;

[Authorize(Policy = "PaperOperator")]
public sealed class BacktestsModel(BacktestAdminApiClient jobsApi) : PageModel
{
    private static readonly string[] UtcInputFormats = ["yyyy-MM-dd'T'HH:mm", "yyyy-MM-dd'T'HH:mm:ss"];

    public BackfillFormInput BackfillInput { get; private set; } = BackfillFormInput.New();
    public BacktestFormInput BacktestInput { get; private set; } = BacktestFormInput.New();

    public IReadOnlyList<CandleBackfillJobResponse>? Backfills { get; private set; }
    public string? BackfillListMessage { get; private set; }
    public bool BackfillEndpointUnavailable { get; private set; }
    // Hides the start form; after a recheck it stays set until the job list is read successfully.
    public bool BackfillStartBlocked { get; private set; }
    public CandleBackfillJobResponse? BackfillDetail { get; private set; }
    public string? BackfillDetailMessage { get; private set; }
    public string? BackfillActionMessage { get; private set; }
    // Set when a start may or may not have reached the backend; the form keeps the same ID and input.
    public Guid? UncertainBackfillJobId { get; private set; }
    // Set when a cancellation may or may not have reached the backend; there is no form to resubmit.
    public Guid? UncertainBackfillCancelJobId { get; private set; }

    public IReadOnlyList<BacktestJobResponse>? Backtests { get; private set; }
    public string? BacktestListMessage { get; private set; }
    public bool BacktestEndpointUnavailable { get; private set; }
    public bool BacktestStartBlocked { get; private set; }
    public BacktestJobDetailResponse? BacktestDetail { get; private set; }
    public string? BacktestDetailMessage { get; private set; }
    public string? BacktestActionMessage { get; private set; }
    public Guid? UncertainBacktestJobId { get; private set; }

    // Refresh re-reads the selected jobs, but never repeats the one-time outcome message.
    public IDictionary<string, string> RefreshRouteValues { get; } = new Dictionary<string, string>(StringComparer.Ordinal);
    public async Task<IActionResult> OnGetAsync(
        [FromQuery(Name = "backfill")] Guid? backfillId,
        [FromQuery(Name = "backtest")] Guid? backtestId,
        [FromQuery(Name = "outcome")] string? outcome)
    {
        BackfillActionMessage = outcome switch
        {
            "backfill_accepted" => "The backend accepted a new backfill job. Its current status is shown below.",
            "backfill_existing" =>
                "A backfill job with this ID and the same input already existed; no new job was started.",
            "backfill_cancel_pending" =>
                "Cancellation was requested. The backend still reported the job as queued or running: " +
                "the current window may still be fetched, so refresh to see whether it has stopped.",
            "backfill_cancelled" => "The backend reported the job as cancelled.",
            "backfill_cancel_finished" =>
                "The job had already finished before the cancellation request; nothing was cancelled.",
            _ => null,
        };
        BacktestActionMessage = outcome switch
        {
            "backtest_accepted" => "The backend accepted a new backtest job. Its current status is shown below.",
            "backtest_existing" =>
                "A backtest job with this ID and the same input already existed; no new job was started.",
            _ => null,
        };

        await LoadAsync(backfillId is { } bf && bf != Guid.Empty ? bf : null,
            backtestId is { } bt && bt != Guid.Empty ? bt : null);
        return Page();
    }

    public async Task<IActionResult> OnPostStartBackfillAsync([FromForm(Name = "backfill")] BackfillFormInput? input)
    {
        BackfillInput = input ?? BackfillFormInput.New();
        var jobId = ParseJobId(BackfillInput.JobId);
        var start = ParseUtc(BackfillInput.Start);
        var end = ParseUtc(BackfillInput.End);
        var actor = User.FindFirstValue(ClaimTypes.Name);
        if (jobId is null)
        {
            BackfillActionMessage = "The form is invalid. Open a new form and try again.";
        }
        else if (!RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            BackfillActionMessage = "The signed-in operator name is not valid for admin jobs.";
        }
        else if (string.IsNullOrWhiteSpace(BackfillInput.Market) || BackfillInput.Market.Length > 64 ||
                 !CandleBackfillTimeframes.IsKnown(BackfillInput.Timeframe) || start is null || end is null)
        {
            BackfillActionMessage =
                "Enter a market, choose a timeframe and enter start and end as UTC date and time (yyyy-MM-ddTHH:mm).";
        }
        else
        {
            var result = await jobsApi.StartBackfillAsync(
                jobId.Value, BackfillInput.Market, BackfillInput.Timeframe!, start.Value, end.Value, actor!,
                HttpContext.RequestAborted);
            if (result.Value is { } job)
            {
                return RedirectToPage("/Admin/Backtests", new
                {
                    backfill = job.Id.ToString("D", CultureInfo.InvariantCulture),
                    outcome = result.Created ? "backfill_accepted" : "backfill_existing",
                });
            }

            var error = result.Error!;
            if (error.IsUncertain)
            {
                UncertainBackfillJobId = jobId;
            }

            BackfillActionMessage = DescribeStart(error, "backfill_in_progress", "A backfill job is already running.");
        }

        await LoadAsync(null, null);
        return Page();
    }

    public async Task<IActionResult> OnPostCancelBackfillAsync([FromForm(Name = "job_id")] string? jobIdText)
    {
        var jobId = ParseJobId(jobIdText);
        if (jobId is null)
        {
            BackfillActionMessage = "The cancellation request is invalid. Refresh the page and try again.";
            await LoadAsync(null, null);
            return Page();
        }

        var result = await jobsApi.CancelBackfillAsync(jobId.Value, HttpContext.RequestAborted);
        if (result.Value is { } job)
        {
            return RedirectToPage("/Admin/Backtests", new
            {
                backfill = job.Id.ToString("D", CultureInfo.InvariantCulture),
                outcome = job.Status switch
                {
                    CandleBackfillStatuses.Cancelled => "backfill_cancelled",
                    CandleBackfillStatuses.Queued or CandleBackfillStatuses.Running => "backfill_cancel_pending",
                    _ => "backfill_cancel_finished",
                },
            });
        }

        var error = result.Error!;
        if (error.IsUncertain)
        {
            UncertainBackfillCancelJobId = jobId;
            BackfillActionMessage = UncertainCause(error) +
                ". The outcome of the cancellation request is unknown. Check the job status before trying again.";
        }
        else
        {
            BackfillActionMessage = error.Kind == AdminJobErrorKind.UnknownJob
                ? "No backfill job with this ID was found."
                : Describe(error);
        }

        await LoadAsync(null, null);
        return Page();
    }

    public async Task<IActionResult> OnPostStartBacktestAsync([FromForm(Name = "backtest")] BacktestFormInput? input)
    {
        BacktestInput = input ?? BacktestFormInput.New();
        var jobId = ParseJobId(BacktestInput.JobId);
        var start = ParseUtc(BacktestInput.Start);
        var end = ParseUtc(BacktestInput.End);
        var actor = User.FindFirstValue(ClaimTypes.Name);
        if (jobId is null)
        {
            BacktestActionMessage = "The form is invalid. Open a new form and try again.";
        }
        else if (!RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            BacktestActionMessage = "The signed-in operator name is not valid for admin jobs.";
        }
        else if (string.IsNullOrWhiteSpace(BacktestInput.Market) || BacktestInput.Market.Length > 64 ||
                 start is null || end is null)
        {
            BacktestActionMessage = "Enter a market and enter start and end as UTC date and time (yyyy-MM-ddTHH:mm).";
        }
        else if (!BacktestInput.FinancialValues.All(DecimalText.IsValidRequestValue))
        {
            BacktestActionMessage =
                "Enter every amount and assumption as a plain decimal number with a dot as decimal separator, " +
                "for example 1000.50 or 0.0025, without spaces or thousands separators.";
        }
        else
        {
            var result = await jobsApi.StartBacktestAsync(
                jobId.Value, BacktestInput.Market, start.Value, end.Value,
                BacktestInput.StartingCash!, BacktestInput.DesiredQuantity!,
                BacktestInput.PriceStep!, BacktestInput.QuantityStep!,
                BacktestInput.MinimumBaseQuantity!, BacktestInput.MinimumQuoteNotional!,
                BacktestInput.TakerFeeRate!, BacktestInput.SpreadFraction!, BacktestInput.SlippageFraction!,
                actor!, HttpContext.RequestAborted);
            if (result.Value is { } job)
            {
                return RedirectToPage("/Admin/Backtests", new
                {
                    backtest = job.Id.ToString("D", CultureInfo.InvariantCulture),
                    outcome = result.Created ? "backtest_accepted" : "backtest_existing",
                });
            }

            var error = result.Error!;
            if (error.IsUncertain)
            {
                UncertainBacktestJobId = jobId;
            }

            BacktestActionMessage = DescribeStart(error, "backtest_in_progress", "A backtest job is already running.");
        }

        await LoadAsync(null, null);
        return Page();
    }

    // Re-reads availability while keeping an uncertain start's original job ID and input; never mutates.
    public async Task<IActionResult> OnPostRecheckBackfillAsync([FromForm(Name = "backfill")] BackfillFormInput? input)
    {
        if (input is not null && ParseJobId(input.JobId) is { } jobId)
        {
            BackfillInput = input;
            UncertainBackfillJobId = jobId;
            BackfillActionMessage = RecheckMessage;
        }
        else
        {
            BackfillActionMessage = "The kept request is invalid. Open a new form and check the job status first.";
        }

        await LoadAsync(null, null);
        // Only a successful list read proves the endpoint is back; a timeout or 502 keeps the request read-only.
        BackfillStartBlocked = UncertainBackfillJobId is not null && Backfills is null;
        return Page();
    }

    public async Task<IActionResult> OnPostRecheckBacktestAsync([FromForm(Name = "backtest")] BacktestFormInput? input)
    {
        if (input is not null && ParseJobId(input.JobId) is { } jobId)
        {
            BacktestInput = input;
            UncertainBacktestJobId = jobId;
            BacktestActionMessage = RecheckMessage;
        }
        else
        {
            BacktestActionMessage = "The kept request is invalid. Open a new form and check the job status first.";
        }

        await LoadAsync(null, null);
        BacktestStartBlocked = UncertainBacktestJobId is not null && Backtests is null;
        return Page();
    }

    private const string RecheckMessage =
        "Availability was checked again; nothing was sent to start a job. " +
        "The outcome of the original start is still unknown.";

    private async Task LoadAsync(Guid? backfillId, Guid? backtestId)
    {
        var cancellationToken = HttpContext.RequestAborted;
        if (backfillId is { } refreshBackfill)
        {
            RefreshRouteValues["backfill"] = refreshBackfill.ToString("D", CultureInfo.InvariantCulture);
        }

        if (backtestId is { } refreshBacktest)
        {
            RefreshRouteValues["backtest"] = refreshBacktest.ToString("D", CultureInfo.InvariantCulture);
        }

        // Each section loads on its own, so an unavailable endpoint never blocks the other one.
        var backfills = await jobsApi.ListBackfillsAsync(cancellationToken);
        Backfills = backfills.Value;
        if (backfills.Error is { } backfillError)
        {
            BackfillEndpointUnavailable = backfillError.Kind == AdminJobErrorKind.EndpointUnavailable;
            BackfillStartBlocked = BackfillEndpointUnavailable;
            BackfillListMessage = BackfillEndpointUnavailable
                ? "The historical candle backfill endpoint is not available. It is disabled on the backend or not deployed."
                : Describe(backfillError);
        }

        if (backfillId is { } selectedBackfill && !BackfillEndpointUnavailable)
        {
            var detail = await jobsApi.GetBackfillAsync(selectedBackfill, cancellationToken);
            BackfillDetail = detail.Value;
            if (detail.Error is { } error)
            {
                BackfillDetailMessage = error.Kind == AdminJobErrorKind.UnknownJob
                    ? "No backfill job with this ID was found."
                    : Describe(error);
            }
        }

        var backtests = await jobsApi.ListBacktestsAsync(cancellationToken);
        Backtests = backtests.Value;
        if (backtests.Error is { } backtestError)
        {
            BacktestEndpointUnavailable = backtestError.Kind == AdminJobErrorKind.EndpointUnavailable;
            BacktestStartBlocked = BacktestEndpointUnavailable;
            BacktestListMessage = BacktestEndpointUnavailable
                ? "The backtest endpoint is not available. It is disabled on the backend or not deployed."
                : Describe(backtestError);
        }

        if (backtestId is { } selectedBacktest && !BacktestEndpointUnavailable)
        {
            var detail = await jobsApi.GetBacktestAsync(selectedBacktest, cancellationToken);
            BacktestDetail = detail.Value;
            if (detail.Error is { } error)
            {
                BacktestDetailMessage = error.Kind == AdminJobErrorKind.UnknownJob
                    ? "No backtest job with this ID was found."
                    : Describe(error);
            }
        }
    }

    private static string DescribeStart(AdminJobError error, string inProgressCode, string inProgressMessage)
    {
        if (error.IsUncertain)
        {
            return UncertainCause(error) +
                   ". The outcome is unknown: the job may or may not have been started. Check its status before " +
                   "trying again.";
        }

        if (error.Kind == AdminJobErrorKind.Conflict && error.Code == "job_id_conflict")
        {
            return "This job ID already exists with different input. Check that job, or open a new form " +
                   "to start a separate job.";
        }

        if (error.Kind == AdminJobErrorKind.Conflict && error.Code == inProgressCode)
        {
            return inProgressMessage + " Wait until it has finished.";
        }

        return Describe(error);
    }

    // Names why a mutation outcome is unknown without claiming success or failure.
    private static string UncertainCause(AdminJobError error) => error.Kind switch
    {
        AdminJobErrorKind.InvalidResponse => "The backend returned an invalid response",
        AdminJobErrorKind.Timeout => "The request to the backend timed out",
        AdminJobErrorKind.ConnectionFailed => "Could not complete the connection to the backend admin API",
        _ => "The backend admin API returned an unexpected response",
    };

    private static string Describe(AdminJobError error) => (error.Kind, error.Code) switch
    {
        (AdminJobErrorKind.Unprocessable, "invalid_range") => "The period is invalid: start must be before end.",
        (AdminJobErrorKind.Unprocessable, "unaligned_range") =>
            "Start and end must be aligned to the timeframe (whole minutes for 1m).",
        (AdminJobErrorKind.Unprocessable, "end_not_finalizable") =>
            "The end time is too recent: those candles are not final yet.",
        (AdminJobErrorKind.Unprocessable, "range_too_large") => "The period is larger than the backend allows.",
        (AdminJobErrorKind.Unprocessable, "market_not_allowed") => "This market is not allowed by the backend.",
        (AdminJobErrorKind.Unprocessable, "instrument_mapping_not_found") =>
            "The backend has no Bitvavo instrument mapping for this market.",
        (AdminJobErrorKind.Unprocessable, "unsupported_timeframe") => "The backend does not support this timeframe.",
        (AdminJobErrorKind.Unprocessable, "warmup_out_of_range") =>
            "The start is too early: the 250-candle warm-up before it is outside the supported date range.",
        (AdminJobErrorKind.Unprocessable, "unsupported_source") => "The backend does not support this candle source.",
        (AdminJobErrorKind.Unprocessable, "invalid_backtest_input") =>
            "The backend rejected the backtest input (amounts or assumptions are not consistent).",
        (AdminJobErrorKind.Unprocessable, _) => "The backend rejected the submitted input as invalid.",
        (AdminJobErrorKind.Conflict, _) => "The backend rejected the request because of a conflict.",
        (AdminJobErrorKind.Unauthorized, _) => "The backend rejected the admin credential.",
        (AdminJobErrorKind.Unavailable, _) => "The job store is currently unavailable.",
        (AdminJobErrorKind.EndpointUnavailable, _) => "The endpoint is not available on the backend.",
        (AdminJobErrorKind.UnknownJob, _) => "No job with this ID was found.",
        (AdminJobErrorKind.InvalidResponse, _) => "The backend returned an invalid response.",
        (AdminJobErrorKind.Timeout, _) => "The request to the backend timed out.",
        (AdminJobErrorKind.ConnectionFailed, _) => "Could not connect to the backend admin API.",
        _ => "The backend admin API returned an unexpected response.",
    };

    private static Guid? ParseJobId(string? text) =>
        Guid.TryParseExact(text, "D", out var id) && id != Guid.Empty ? id : null;

    // Form times are UTC wall-clock values; neither the browser nor the server time zone is applied.
    internal static DateTimeOffset? ParseUtc(string? text) =>
        DateTime.TryParseExact(text, UtcInputFormats, CultureInfo.InvariantCulture,
            DateTimeStyles.AdjustToUniversal | DateTimeStyles.AssumeUniversal, out var value)
            ? new DateTimeOffset(DateTime.SpecifyKind(value, DateTimeKind.Utc), TimeSpan.Zero)
            : null;

    public static string Utc(DateTimeOffset? value) =>
        value?.UtcDateTime.ToString("yyyy-MM-dd HH:mm:ss 'UTC'", CultureInfo.InvariantCulture) ?? "—";

    public static string Optional(string? value) => value ?? "Not available";

    public static string DescribeBacktestError(string? code) => code switch
    {
        null => "None",
        "no_candles" =>
            "no_candles: no stored bitvavo_history candles were found for this period and its warm-up. " +
            "Backfill the data first.",
        "incomplete_candle_series" =>
            "incomplete_candle_series: the stored candles for the period and its 250-candle warm-up have gaps " +
            "or invalid candles. Missing candles are not repaired.",
        "interrupted" =>
            "interrupted: the backend stopped while the job was queued or running; it is not resumed. " +
            "Start a new job.",
        "invalid_backtest_input" => "invalid_backtest_input: the amounts or assumptions are not consistent.",
        "simulation_failed" => "simulation_failed: the simulation could not complete.",
        "report_failed" => "report_failed: the performance report could not be built or read.",
        "store_unavailable" => "store_unavailable: the job store was unavailable.",
        "internal_error" => "internal_error: the job failed unexpectedly.",
        _ => "The job failed with an unrecognised error code.",
    };

    public static string DescribeBackfillError(string? code) => code switch
    {
        null => "None",
        "interrupted" => "interrupted: the backend stopped while the job was active; it is not resumed.",
        "rate_limited" => "rate_limited: Bitvavo rate-limited the requests.",
        "timeout" => "timeout: a request to Bitvavo timed out.",
        "connection_failed" => "connection_failed: the connection to Bitvavo failed.",
        "interval_rejected" => "interval_rejected: Bitvavo rejected the requested interval.",
        "invalid_response" => "invalid_response: the historical candle provider returned a response that could not be used.",
        "unexpected_page_size" => "unexpected_page_size: the provider returned an unexpected number of candles for a window.",
        "no_progress" => "no_progress: fetching stopped advancing through the period.",
        "store_unavailable" => "store_unavailable: the candle or job store was unavailable.",
        "internal_error" => "internal_error: the job failed unexpectedly.",
        _ => "The job failed with an unrecognised error code.",
    };
}

public sealed class BackfillFormInput
{
    public string? JobId { get; set; }
    public string? Market { get; set; }
    public string? Timeframe { get; set; }
    public string? Start { get; set; }
    public string? End { get; set; }

    internal static BackfillFormInput New() => new()
    {
        JobId = Guid.NewGuid().ToString("D", CultureInfo.InvariantCulture),
        Timeframe = "1m",
    };
}

// Financial inputs stay strings: no binding through decimal, double or the request culture.
public sealed class BacktestFormInput
{
    public string? JobId { get; set; }
    public string? Market { get; set; }
    public string? Start { get; set; }
    public string? End { get; set; }
    public string? StartingCash { get; set; }
    public string? DesiredQuantity { get; set; }
    public string? PriceStep { get; set; }
    public string? QuantityStep { get; set; }
    public string? MinimumBaseQuantity { get; set; }
    public string? MinimumQuoteNotional { get; set; }
    public string? TakerFeeRate { get; set; }
    public string? SpreadFraction { get; set; }
    public string? SlippageFraction { get; set; }

    internal IEnumerable<string?> FinancialValues =>
    [
        StartingCash, DesiredQuantity, PriceStep, QuantityStep, MinimumBaseQuantity,
        MinimumQuoteNotional, TakerFeeRate, SpreadFraction, SlippageFraction,
    ];

    internal static BacktestFormInput New() => new()
    {
        JobId = Guid.NewGuid().ToString("D", CultureInfo.InvariantCulture),
    };
}
